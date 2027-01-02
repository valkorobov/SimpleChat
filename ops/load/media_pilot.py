"""Measure Go Media in a fresh, loopback-only project."""

import argparse
import asyncio
import hashlib
import json
import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic as clock
from unittest.mock import patch

import httpx
from fixture import HERE, environment
from media_workload import (
    BINARY,
    POLL,
    ChatTraffic,
    Client,
    Sample,
    corpus,
    manifest,
    timings,
    uploads,
)
from read_metrics import inspect
from reads import require
from storage_guard import verify_project

SCENARIOS = (
    "idle",
    "single",
    "parallel",
    "large",
    "burst",
    "residual",
    "copy",
    "cancel",
    "text",
    "mixed",
)
CONTROL = Sample("file", "control.bin", BINARY, b"simplechat-media-control")
# Run inside an ephemeral ClamAV container, never the source of the snapshot.
COPY_SIGNATURES = """
set -eu
cd /var/lib/clamav
for db in main daily bytecode; do
    set -- /snapshot/$db.c[vl]d
    test "$#" -eq 1 && test -f "$1" && test ! -L "$1" || exit 1
    cp "$1" .
done
sha256sum *.c[vl]d
"""
CLAMD = """
import socket,time
for _ in range(120):
    try:
        with socket.create_connection(('clamav',3310), timeout=1) as conn:
            conn.sendall(b'zPING\\0')
            if conn.recv(5) == b'PONG\\0':
                break
    except OSError:
        pass
    time.sleep(1)
else:
    raise RuntimeError('No PONG from ClamAV')
with socket.create_connection(('clamav',3310), timeout=5) as conn:
    conn.sendall(b'zVERSION\\0')
    print(conn.recv(4096).rstrip(b'\\0').decode().split('/')[0:2])
"""
OBJECTS = """
import json
from simplechat.media.infrastructure.storage import Storage
store = Storage.from_env()
pages = store._objects.get_paginator("list_objects_v2").paginate(Bucket=store.bucket)
print(json.dumps({row["Key"]:row["Size"] for page in pages for row in page.get("Contents",[])}))
"""


def save(path, data):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    temporary.replace(path)


def build_tags(stack, services):
    """Only retag the build outputs of the disposable project, never public images."""
    prefix = stack.name + "-"
    tags = {}
    for service in services.values():
        image = service.get("image", "")
        if service.get("build") and image.startswith(prefix):
            suffix = image.removeprefix(prefix)
            require(re.fullmatch(r"[a-z0-9-]+:local", suffix), "Unexpected build image")
            tags[suffix] = image
    require("backend:local" in tags, "Missing Python backend")
    return tags


@dataclass
class MediaProject:
    signatures: str
    images: Path | None
    skip_build: bool
    browser: bool = False

    def configure(self, stack):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", self.signatures):
            raise ValueError(
                "Set LOAD_MEDIA_SIGNATURES to a local volume containing a pinned ClamAV database"
            )
        if self.skip_build and not self.images:
            raise ValueError("--skip-build requires --images from a previous build")
        stack.env.update(
            SIMPLECHAT_FORWARDING="1",
            SIMPLECHAT_VOICE_MESSAGES="1",
            SIMPLECHAT_VOICE_TRANSCRIPTION="0",
        )
        stack.command += ["-f", str(HERE / "media.yaml")]
        if self.browser:
            stack.command += ["-f", str(HERE / "realtime-browser.yaml")]

    async def prepare_images(self, stack, roles):
        config = json.loads(await stack.compose("config", "--format", "json"))
        tags = build_tags(stack, config["services"])
        require("media-go:local" in tags, "Missing Go Media build")
        self.project_tags = set(tags.values())
        if self.skip_build:
            stored = json.loads(self.images.read_text())
            require(
                tags.keys() == stored.keys(),
                "Images do not match this Compose configuration",
            )
            for suffix, target in tags.items():
                source = stored[suffix]
                require(re.fullmatch("sha256:[0-9a-f]{64}", source), "Bad cached image ID")
                await inspect(stack, "tag", source, target)
        else:
            await stack.compose("build", "--with-dependencies", *roles)
        ids = await inspect(stack, "image", "inspect", "--format", "{{.Id}}", *tags.values())
        self.tags = dict(zip(tags, ids.splitlines(), strict=True))
        if self.skip_build:
            require(stored == self.tags, "Cached image ID changed")
        elif self.images:
            for suffix, image in self.tags.items():
                # Keep the cache available after the isolated project is removed.
                cache = f"sc-media-{suffix.split(':')[0]}:{image.removeprefix('sha256:')}"
                await inspect(stack, "tag", image, cache)
            save(self.images, self.tags)

    async def remove_tags(self, stack):
        """Compose down --rmi local leaves explicit project image tags."""
        verify_project(stack)
        names = await inspect(
            stack,
            "image",
            "ls",
            "--format",
            "{{.Repository}}:{{.Tag}}",
            "--filter",
            f"reference={stack.name}-*:local",
        )
        tags = set(names.splitlines())
        if tags:
            require(tags <= getattr(self, "project_tags", set()), "Unexpected Media project tag")
            await inspect(stack, "image", "rm", *sorted(tags))

    async def start(self, stack, roles):
        verify_project(stack)
        await inspect(stack, "volume", "inspect", "--format", "{{.Name}}", self.signatures)
        await self.prepare_images(stack, roles)
        sums = await stack.compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "--entrypoint",
            "sh",
            "-v",
            f"{self.signatures}:/snapshot:ro",
            "clamav",
            "-ec",
            COPY_SIGNATURES,
        )
        self.signatures_hash = hashlib.sha256(sums.encode()).hexdigest()
        self.started = clock()
        await stack.compose("up", "-d", "--wait", "--no-build", *roles)
        self.clamd = await stack.compose("exec", "-T", "chat", "python", "-c", CLAMD)
        self.ffmpeg = (
            await stack.compose("exec", "-T", "media", "ffmpeg", "-version")
        ).splitlines()[0]


@asynccontextmanager
async def project(images=None, skip_build=False, signatures=None, record=None, *, browser=False):
    """Shared by the workload and separate fault tests."""
    settings = MediaProject(
        signatures or os.getenv("LOAD_MEDIA_SIGNATURES", ""),
        Path(images) if images else None,
        skip_build,
        browser,
    )
    with patch.dict(
        os.environ,
        LOAD_CHAT_READ="both",
        LOAD_SESSION="go",
        LOAD_CHAT_ACCESS="chat",
        LOAD_CHAT_SEND_CONCURRENCY="0",
        LOAD_CHAT_WORKERS="1",
        LOAD_PROFILE_OWNER="profile",
        LOAD_PROFILE_SESSION_OWNER="session",
        LOAD_PRESENCE_SESSION_OWNER="session",
    ):
        async with (
            environment(
                None,
                storage=True,
                inbox_mode="v1",
                media_pilot=settings,
                storage_record=record,
            ) as (db, data, tls, endpoint, stack),
            httpx.AsyncClient(
                base_url="https://" + endpoint, verify=tls, trust_env=False, timeout=140
            ) as http,
        ):
            require(
                stack.media_metadata["media_image"] == settings.tags["media-go:local"],
                "Unexpected Media image",
            )
            yield (http if browser else Client(http, data, db, tls, endpoint)), stack


async def list_objects(stack):
    result = await stack.compose(
        "run", "--rm", "--no-deps", "-T", "media-probe", "python", "-c", OBJECTS
    )
    return json.loads(result)


async def verify_results(client, stack, rows, cancelled):
    """Check all objects, including copies and cancellations. Never query S3 inside timed windows."""
    drained = await asyncio.wait_for(stack.drain(), timeout=120)
    output = await stack.compose(
        "exec",
        "-T",
        "kafka",
        "/opt/kafka/bin/kafka-get-offsets.sh",
        "--bootstrap-server",
        "kafka:9092",
        "--topic",
        "delivery.dlq.v1",
        "--time",
        "latest",
    )
    offsets = {
        int(match[1]): int(match[2])
        for match in re.finditer(r"(?m)^delivery\.dlq\.v1:(\d+):(\d+)$", output)
    }
    require(offsets == {0: 0, 1: 0, 2: 0}, "Unexpected or unreadable DLQ")
    assets = await client.db.fetch("""
        SELECT id, upload_id, status, size, digest, content_size, has_preview, removed,
               input_removed, message_id, copy_from FROM media_assets
    """)
    jobs = await stack.databases["media"].fetch("SELECT id, kind FROM media_jobs")
    completed = {str(r["id"]): r["kind"] for r in jobs}
    known = {row.asset: row for row in rows}
    require(
        len(known) == len(rows) == len(assets) == len(jobs),
        "Missing or duplicate media jobs",
    )
    objects = await list_objects(stack)
    expected = {}
    for asset in assets:
        uid = str(asset["id"])
        row = known[uid]
        require(asset["digest"] == row.sample.digest, "Stored source checksum mismatch")
        # Chat Write clears copy_from when it attaches a forward. Only
        # original uploads have a client PUT grant and a staging object.
        copied = "upload_id" not in row.grant
        if copied:
            require(asset["input_removed"], "Copy incorrectly scheduled for staging cleanup")
        else:
            require(
                not asset["input_removed"],
                "Staging cleanup overlapped another workload",
            )
            expected[f"incoming/{asset['upload_id']}"] = len(row.sample.data)
        if uid in cancelled:
            require(
                asset["removed"]
                and asset["status"] == "cancelled"
                and completed[uid] == "media.deleted",
                "Cancellation was not applied",
            )
            continue
        require(
            str(asset["message_id"]) == row.message_id and asset["status"] == "attached",
            "Attachment was not applied to Chat",
        )
        require(
            completed[uid] == ("media.copied" if copied else "media.ready"),
            "Unexpected terminal job state",
        )
        expected[f"objects/{uid}/content"] = asset["content_size"]
        if asset["has_preview"]:
            key = f"objects/{uid}/preview"
            require(objects.get(key, 0) > 0, "Preview is missing")
            expected[key] = objects[key]
    require(objects == expected, "Unexpected number or size of MinIO objects")
    return {
        "drain": drained,
        "dlq": sum(offsets.values()),
        "jobs": len(jobs),
        "objects": len(objects),
        "cancelled": len(cancelled),
    }


async def integrity_after_delay(client, stack, row=None):
    """Optional separate check of both sides of the actual 11-minute expiry."""
    if row is None:
        row = await client.upload(CONTROL)
        await client.verify(row)
    key = f"incoming/{row.grant['upload_id']}"
    require(key in await list_objects(stack), "Staging object missing on completion")
    async with asyncio.timeout(730):
        while True:
            result = await client.db.fetchrow(
                """
                SELECT EXTRACT(epoch FROM clock_timestamp()-created_at)::float8 AS age,input_removed
                FROM media_assets WHERE id=$1
            """,
                row.asset,
            )
            if result["input_removed"]:
                require(
                    result["age"] >= 660,
                    "Removed staging object before the retention deadline",
                )
                break
            if 640 <= result["age"] < 650:
                require(key in await list_objects(stack), "Removed staging object too early")
            await asyncio.sleep(4)
    require(key not in await list_objects(stack), "Expired staging object remains")
    await client.download(row)
    return {"age_s": round(result["age"], 2), "removed": True, "content_intact": True}


def describe(rows):
    return {
        "objects": len(rows),
        "bytes": sum(len(r.sample.data) for r in rows),
        "polls": sum(r.polls for r in rows),
        "put_ms": timings(r.put for r in rows if r.put),
        "ready_ms": timings(r.ready for r in rows if r.ready),
        "total_ms": timings(r.total for r in rows),
        "by_kind": {
            k: timings(r.ready for r in rows if r.sample.kind == k and r.ready)
            for k in sorted({r.sample.kind for r in rows})
        },
    }


async def scheduled(traffic, client, samples, seconds):
    start = clock()
    lag, rows = [], []

    async def upload(index, deadline):
        lag.append(clock() - deadline)
        rows.append(await client.upload(samples[index]))

    async with asyncio.TaskGroup() as group:
        text = group.create_task(traffic.text_window(seconds))
        for index in range(len(samples)):
            deadline = start + index * 2
            await asyncio.sleep(max(0, deadline - clock()))
            group.create_task(upload(index, deadline))
        await asyncio.sleep(max(0, start + seconds - clock()))
        at_deadline = {
            "ready": len(rows),
            "accepted": len(traffic.accepted),
            "delivered": len(traffic.accepted.keys() & traffic.visible.keys()),
        }
    return rows, {
        "text_ms": text.result(),
        "schedule_ms": timings(lag),
        "at_deadline": at_deadline,
        "scheduled_seconds": seconds,
        "tail_s": round(max(0, clock() - start - seconds), 4),
    }


async def exercise(args, client, stack, groups, report):
    from media_metrics import background, observe

    selected = args.only
    quick = args.quick
    rows, cancelled = [], set()
    begin = clock()
    probe = await client.upload(CONTROL)
    report["startup_s"] = round(clock() - stack.media_pilot.started, 3)
    received = await client.verify(probe)
    report["control_total_ms"] = round(1000 * (received - begin), 2)
    report["control_ready_ms"] = round(1000 * probe.ready, 2)
    rows.append(probe)
    await asyncio.wait_for(stack.drain(), timeout=90)
    windows = report["windows"]
    traffic = None
    async with observe(stack) as observer:
        try:
            for name in SCENARIOS:
                if name not in selected:
                    continue
                print(f"{report['impl']} · {name}", flush=True)
                values = {}
                results = []
                if name == "idle":
                    await asyncio.sleep(1 if quick else 30)
                if name == "residual":
                    await asyncio.sleep(2 if quick else 60)
                if name in ("copy", "cancel"):
                    count = 2 if quick else 20
                    prepared = await uploads(
                        client,
                        groups["source"] * (1 if name == "copy" else count // 2),
                        1,
                    )
                    if name == "copy":
                        for row in prepared:
                            await client.verify(row)
                    rows.extend(prepared)
                    await asyncio.wait_for(stack.drain(), 90)
                if name in ("text", "mixed") and not traffic:
                    traffic = ChatTraffic(client.http, client.data, client.tls, client.endpoint)
                    await traffic.connect_peers()
                async with observer.window(name) as metrics:
                    start = clock()
                    if name == "idle":
                        await asyncio.sleep(3 if quick else 90)
                    elif name == "residual":
                        await asyncio.sleep(3 if quick else 5)
                    elif name in ("single", "parallel", "large", "burst"):
                        batch = groups["batch" if name in ("single", "parallel") else name]
                        results = await uploads(
                            client, batch, 4 if name in ("parallel", "burst") else 1
                        )
                    elif name == "copy":
                        results = [await client.forward(prepared[i % 2]) for i in range(count)]
                    elif name == "cancel":
                        times = [await client.cancel(row) for row in prepared]
                        values = {
                            "cancel_ms": timings(times),
                            "objects": len(times),
                            "bytes": sum(len(r.sample.data) for r in prepared),
                        }
                        cancelled.update(r.asset for r in prepared)
                    else:
                        seconds = 4 if quick else 60
                        samples = groups["batch"][: seconds // 2] if name == "mixed" else []
                        results, values = await scheduled(traffic, client, samples, seconds)
                    seconds = clock() - start
                item = (
                    describe(results) | values | {"metrics": metrics, "seconds": round(seconds, 4)}
                )
                windows[name] = item
                rows.extend(results)
                if name == "copy":
                    originals = [await client.download(row) for row in prepared]
                    for i, copy in enumerate(results):
                        digest = await client.download(copy, reader=client.headers)
                        require(
                            digest == originals[i % 2],
                            "Copy content differs from original",
                        )
                        if i % 2:
                            preview = await client.download(
                                copy, reader=client.headers, preview=True
                            )
                            require(
                                preview == await client.download(prepared[1], preview=True),
                                "Copy preview differs from original",
                            )
                elif results:
                    delivery = []
                    for row in results:
                        attach_start = clock()
                        received = await client.peer(row.client).verify(row)
                        delivery.append(received - attach_start)
                    # Attach and fetch after the timed window, excluding the
                    # queue of verifications waiting for the batch to finish.
                    item["attach_download_ms"] = timings(delivery)
                if results or name in ("text", "cancel"):
                    item["drain"] = await asyncio.wait_for(stack.drain(), 90)
                print(f"{name} · {seconds:.2f} s · {item['objects']} objects", flush=True)
        finally:
            if traffic:
                await traffic.close()
                require(not traffic.errors, "WSS session errors")
    report["verified"] = await verify_results(client, stack, rows, cancelled)
    report["background"] = await background(stack)


async def run(args, report):
    groups = corpus(args.quick, args.only)
    report["inputs"] = manifest(groups)
    async with project(args.images, args.skip_build, args.signatures, report["project"]) as (
        client,
        stack,
    ):
        pilot = stack.media_pilot
        report.update(
            image=stack.media_metadata["media_image"],
            media_sha256=stack.media_metadata["media_sha256"],
            signatures_sha256=pilot.signatures_hash,
            clamd=pilot.clamd,
            ffmpeg=pilot.ffmpeg,
            vm_disk_kib=int(
                (await stack.compose("exec", "-T", "media", "df", "-kP", "/tmp"))
                .splitlines()[-1]
                .split()[1]
            ),
        )
        if args.only == {"retention"}:
            report["retention"] = await integrity_after_delay(client, stack)
        else:
            await exercise(args, client, stack, groups, report)
    require(report["project"].get("cleaned"), "Project cleanup not confirmed")


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--signatures",
        default=os.getenv("LOAD_MEDIA_SIGNATURES"),
        help="Read-only ClamAV volume",
    )
    parser.add_argument(
        "--images", type=Path, help="Local Docker image ID cache shared between runs"
    )
    parser.add_argument(
        "--skip-build", action="store_true", help="Require cached images from --images"
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Reduced calibration, excluded from comparison",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--only",
        default=",".join(SCENARIOS),
        help="Comma-separated scenarios in fixed order or retention in a separate run",
    )
    args = parser.parse_args()
    args.only = set(args.only.split(","))
    if args.only != {"retention"} and not args.only.issubset(SCENARIOS):
        parser.error("Unknown scenario or retention mixed with a timed window")
    if "residual" in args.only and not args.only.intersection(("large", "burst")):
        parser.error("residual requires large or burst")
    if not args.signatures or (args.skip_build and not args.images):
        parser.error("Set --signatures or LOAD_MEDIA_SIGNATURES. --skip-build requires --images")
    return args


def main():
    args = arguments()
    report = {
        "started": datetime.now(UTC).isoformat(),
        "impl": "go",
        "quick": args.quick,
        "scenarios": sorted(args.only),
        "poll_interval_ms": POLL * 1000,
        "project": {},
        "windows": {},
        "complete": False,
    }
    try:
        asyncio.run(asyncio.wait_for(run(args, report), timeout=1500))
        report["complete"] = True
    except BaseException as exc:
        report["error"] = type(exc).__name__
        raise
    finally:
        save(args.output, report)


if __name__ == "__main__":
    main()
