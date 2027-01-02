"""Compare list owners, profile lookup and file delivery in a disposable Compose project.

The seed creates deterministic, already processed test objects. No file pipeline,
scanner configuration or live data is modified. Publishing and reading use HTTPS.
"""

import argparse
import asyncio
import hashlib
import json
import os
import platform
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter as clock
from uuid import uuid4

import httpx
from fixture import add_inbox_mode, environment, writer_metadata
from read_metrics import READER, cpu_metrics, host_window, idle_phase, observers, reader_metadata
from run import Load, summary

MIB = 1024**2
SIZES = (10, 100)

# Run in the disposable project's containers with their normal S3 credentials.
OBJECTS = """
import hashlib, json, os, sys
from botocore.exceptions import ClientError
from simplechat.media.infrastructure.storage import Storage

store = Storage.from_env()
assert store is not None
role, probe, *ids = sys.argv[1:]
assert os.environ["SIMPLECHAT_SERVICE"] == role
mime = "application/octet-stream"
incoming = "incoming/" + probe
prefix = "objects/" + probe + "/"

def denied(operation):
    try:
        operation()
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] == 403:
            return
        raise
    raise RuntimeError("Unexpected object access")

if role == "media":
    for name in ("source", "content", "preview"):
        store.put(prefix + name, b"probe", mime)
    hashes = []
    for item in ids:
        asset, size = item.split(":")
        data = bytes(range(256)) * (4096 * int(size))
        store.put("objects/" + asset + "/content", data, mime)
        hashes.append(hashlib.sha256(data).hexdigest())
    print(json.dumps(hashes))
else:
    denied(lambda: store._objects.list_objects_v2(Bucket=store.bucket, MaxKeys=1))
    denied(lambda: store.get(prefix + "source", 5))
    denied(lambda: store.put(prefix + "content", b"test", mime))
    denied(lambda: store.remove(prefix + "content"))
    if role == "chat":
        store.put(incoming, b"probe", mime)
        assert store.size(incoming) == 5
        denied(lambda: store.remove(incoming))
        if os.environ.get("SIMPLECHAT_FILES_OWNER") == "chat":
            for name in ("content", "preview"):
                assert store.get(prefix + name, 5) == b"probe"
        else:
            denied(lambda: store.get(prefix + "content", 5))
            denied(lambda: store.get(prefix + "preview", 5))
    elif role == "file-delivery":
        denied(lambda: store.get(incoming, 5))
        denied(lambda: store.put(incoming, b"test", mime))
        for name in ("content", "preview"):
            assert store.get(prefix + name, 5) == b"probe"
    else:
        raise RuntimeError("Unknown role")
"""


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


async def objects(stack, role, probe, *ids):
    if role == READER:
        await stack.compose(
            "exec",
            "-T",
            role,
            "sh",
            "-ec",
            'test "$SIMPLECHAT_S3_ACCESS_KEY" = simplechat-delivery && '
            'test "$SIMPLECHAT_S3_BUCKET" = simplechat-media && '
            'test "$SIMPLECHAT_S3_ENDPOINT" = http://minio:9000',
        )
        command = ["run", "--rm", "--no-deps", "-T", "file-delivery-probe"]
    elif role == "media":
        command = ["run", "--rm", "--no-deps", "-T", "media-probe"]
    else:
        command = ["exec", "-T", role]
    return await stack.compose(*command, "python", "-c", OBJECTS, role, probe, *ids)


async def seed_files(db, stack, http, data, *, sizes=SIZES):
    headers, chats, _, members = data
    probe = str(uuid4())
    assets = [(uuid4(), size) for size in sizes]
    hashes = json.loads(
        await objects(stack, "media", probe, *(f"{uid}:{size}" for uid, size in assets))
    )
    await objects(stack, "chat", probe)
    await objects(stack, READER, probe)
    files = {}
    for (asset, size), digest in zip(assets, hashes, strict=True):
        # Only the synthetic fixture has these fresh memberships. Binding the ready
        # asset, issuing seq, journaling and authorizing the reader all use the API.
        await db.execute(
            """
            INSERT INTO media_assets (
                id, upload_id, owner_id, chat_id, membership_id, name, kind, size,
                mime, status, created_at, available_at, digest, content_type,
                content_size, has_preview, input_removed, removed
            )
            SELECT $1, gen_random_uuid(), account_id, chat_id, id, 'fixture.bin', 'file', $2,
                   'application/octet-stream', 'ready', now(), now(), $3,
                   'application/octet-stream', $2, false, true, false
            FROM memberships WHERE id = $4
        """,
            asset,
            size * MIB,
            digest,
            members[1, 200],
        )
        sent = await http.post(
            f"/v1/chats/{chats[1]}/messages",
            headers=headers[200] | {"X-Membership-Id": str(members[1, 200])},
            json={
                "kind": "file",
                "client_message_id": str(uuid4()),
                "asset_id": str(asset),
            },
        )
        require(
            sent.status_code == 201,
            f"Cannot publish {size} MiB test object ({sent.status_code})",
        )
        path = f"/v1/messages/{sent.json()['message_id']}/attachment"
        denied = await http.get(path, headers=headers[299])
        require(denied.status_code == 404, "Nonmember was allowed to read a file")
        files[size] = (path, size * MIB, digest)
    return files, probe


async def download(http, reader, file):
    path, size, checksum = file
    digest = hashlib.sha256()
    received = 0
    start = clock()
    first = None
    async with http.stream(
        "GET", path, headers=reader | {"Accept-Encoding": "identity"}
    ) as response:
        require(response.status_code == 200, f"File status {response.status_code}")
        require(response.headers.get("content-length") == str(size), "Incorrect file length")
        require(
            response.headers.get("content-type") == "application/octet-stream",
            "Incorrect MIME",
        )
        require(
            response.headers.get("content-disposition", "").startswith("attachment;"),
            "Unsafe file",
        )
        async for part in response.aiter_raw():
            if first is None and part:
                first = clock() - start
            digest.update(part)
            received += len(part)
    require(received == size and digest.hexdigest() == checksum, "Downloaded bytes differ")
    return first, clock() - start


async def directory(stack, http, headers):
    # Synthetic rows are inserted by an administrator, so the startup reconciliation
    # may have finished before seed(). Force another one only in this test project.
    profiles = stack.databases["profile"]
    count = "SELECT count(*) FROM public_profiles"
    if await profiles.fetchval(count) != 1000:
        await stack.compose("restart", "--no-deps", "profile")
        async with asyncio.timeout(60):
            while await profiles.fetchval(count) != 1000:  # noqa: ASYNC110 - another process writes
                await asyncio.sleep(0.5)
    response = await http.get("/v1/profiles/by-username/avatar", headers=headers[0])
    require(
        response.status_code == 404 and response.json().get("code") == "profile_not_found",
        "Profile lookup was confused with the avatar route",
    )
    return await verify_directory(stack)


async def verify_directory(stack):
    """Compare every public row without restarting or repairing the projection."""
    # Never use the projection as the oracle for the service that maintains it.
    fields = "account_id, username, display_name, profile_version"
    expected = await stack.databases["identity"].fetch(
        f"SELECT {fields} FROM profiles ORDER BY account_id"
    )
    actual = await stack.databases["profile"].fetch(
        f"SELECT {fields} FROM public_profiles ORDER BY account_id"
    )
    require(len(expected) == 1000 and actual == expected, "Incorrect synthetic profile directory")
    return {r["username"]: str(r["account_id"]) for r in expected}


@asynccontextmanager
async def via_chat(stack, owner, service):
    """Recreate the same two owners on rollback and return, in this fixture only."""

    async def recreate():
        if service == READER:
            await stack.compose("run", "--rm", "--no-deps", "-T", "storage-init")
        await stack.compose("up", "-d", "--wait", "--no-deps", "--force-recreate", "chat", "api")

    try:
        stack.env[owner] = "chat"
        await recreate()
        # Fail visibly if the gateway did not actually switch owners.
        await stack.compose("stop", service)
        yield
    finally:
        stack.env.pop(owner, None)
        await stack.compose("start", "--wait", service)
        await recreate()


async def compare_lists(stack, http, headers, samples):
    """Same HTTPS route, same data, no writers. Alternate case order between rounds."""
    cases = {"list_200": headers[200], "backlog_100000": headers[1]}
    reference = {}
    timings = {}

    async def read(case):
        begin = clock()
        response = await http.get("/v1/chats", headers=cases[case])
        body = response.raise_for_status().json()
        elapsed = clock() - begin
        if case == "list_200":
            require(len(body["items"]) == 200, "Expected 200 conversations")
        else:
            require(
                len(body["items"]) == 1 and body["items"][0]["unread_count"] == 100_000,
                "Expected one conversation with 100,000 unread messages",
            )
        # Compare parsed fields and ordering, excluding comparison time from latency.
        require(reference.setdefault(case, body) == body, "Chat and Inbox lists differ")
        return elapsed

    async def measure_owner(name):
        print(f"GET /v1/chats: {name}, {samples} requests per case", flush=True)
        timings[name] = {case: [] for case in cases}
        for i in range(5 + samples):
            for case in cases if i % 2 == 0 else reversed(cases):
                elapsed = await read(case)
                if i >= 5:
                    timings[name][case].append(elapsed)

    await measure_owner("inbox_before")
    cache = stack.databases["inbox"]
    require(
        await cache.fetchval("SELECT count(*) FROM inbox_counts") == 201,
        "Inbox failed to persist all 201 counters",
    )
    async with via_chat(stack, "SIMPLECHAT_INBOX_OWNER", "inbox"):
        await measure_owner("chat")
    await measure_owner("inbox_after")
    report = {}
    for case in cases:
        result = {name: summary(values[case]) for name, values in timings.items()}
        combined = summary(timings["inbox_before"][case] + timings["inbox_after"][case])
        report[case] = {
            **result,
            "inbox_combined": combined,
            "inbox_minus_chat_ms": {
                key: round(combined[key] - result["chat"][key], 2) for key in ("p50", "p95")
            },
        }
    return report


async def phase(snapshot, load, label, directory_ids, options, file=None, *, measured=None):
    elapsed, first = [], []
    downloads = options.parallel if file else 0
    accepted = len(load.accepted)

    async def stream_until(deadline):
        while True:
            ttfb, duration = await download(load.http, load.headers[201], file)
            first.append(ttfb)
            elapsed.append(duration)
            if clock() >= deadline:
                return

    async def search_profiles(begin):
        for i in range(4 * options.seconds):
            await asyncio.sleep(max(0, begin + i / 4 - clock()))
            name = f"load{i:04}"
            row = await load.api(
                20 + i, "/profiles/by-username/@" + name.upper(), label=label + ".search"
            )
            if (
                not isinstance(row, dict)
                or row.get("username") != name
                or row.get("account_id") != directory_ids[name]
            ):
                load.errors["wrong_profile"] += 1

    before, _ = await snapshot()
    begin = clock()
    async with host_window() as metrics, asyncio.TaskGroup() as jobs:
        jobs.create_task(load.phase(label, options.messages_per_second, options.seconds))
        jobs.create_task(search_profiles(begin))
        for _ in range(downloads):
            jobs.create_task(stream_until(begin + options.seconds))
    duration = clock() - begin
    after, rss = await snapshot()
    downloaded_mib = len(elapsed) * (file[1] // MIB) if file else 0
    result = {
        "elapsed_seconds": round(duration, 3),
        "host_metrics": metrics,
        "downloaded_mib": downloaded_mib,
        "verified_downloads": len(elapsed),
        "download_mib_per_second": round(downloaded_mib / duration, 3),
        "cpu": cpu_metrics(before, after, downloaded_mib),
        "rss": rss,
        "milliseconds": {
            "first_byte": summary(first),
            "download": summary(elapsed),
            **{
                name: summary(load.metrics[label + "." + name])
                for name in ("send", "list", "history", "search")
            },
        },
    }
    if measured is not None:
        measured.update(result)
    require(not load.errors, f"Text workload failed: {dict(load.errors)}")
    require(
        len(load.accepted) - accepted == options.messages_per_second * options.seconds,
        "Missing sends",
    )
    return result


async def outage(stack, load, file):
    # Only the temporary project's storage is stopped. Check text before restarting it.
    await stack.compose("stop", "minio")
    try:
        response = await load.http.get(file[0], headers=load.headers[201], timeout=90)
        require(
            response.status_code == 503 and response.json().get("code") == "storage_unavailable",
            "Missing S3 did not produce the expected error",
        )
        before = len(load.accepted)
        await load.send("outage", 1, 1, clock())
        require(len(load.accepted) == before + 1, "Text failed while S3 was unavailable")
        await load.samples("outage", 1)
        require(not load.errors, "History or list unavailable during S3 outage")
    finally:
        await stack.compose("start", "--wait", "minio")
    await download(load.http, load.headers[201], file)


async def file_rollback(stack, load, file, probe):
    async with via_chat(stack, "SIMPLECHAT_FILES_OWNER", READER):
        await objects(stack, "chat", probe)
        await download(load.http, load.headers[201], file)
        denied = await load.http.get(file[0], headers=load.headers[299])
        require(denied.status_code == 404, "Chat bypassed membership on rollback")
    # Confirm the temporary grant is gone, including for the exact same object keys.
    await objects(stack, "chat", probe)
    await objects(stack, READER, probe)
    await download(load.http, load.headers[201], file)
    print("File Delivery rollback, permission removal and recovery passed", flush=True)


async def measure(options):
    async with (
        environment(None, inbox_mode=options.inbox_mode) as (db, data, tls, endpoint, stack),
        httpx.AsyncClient(
            base_url="https://" + endpoint, verify=tls, timeout=30, trust_env=False
        ) as http,
    ):
        reader = await reader_metadata(stack)
        chat_config = {
            "chat_workers": stack.chat_workers,
            **writer_metadata(stack),
            "chat_read": stack.read_mode,
            "chat_read_impl": stack.read_impl,
            "chat_read_sha256": stack.reader_source,
            "chat_send_concurrency": stack.send_concurrency,
        }
        lists = await compare_lists(stack, http, data[0], options.list_samples)
        if options.lists_only:
            return {
                **chat_config,
                "backend_sha256": stack.source,
                "inbox_mode": options.inbox_mode,
                "file_delivery": reader,
                "finished_utc": datetime.now(UTC).isoformat(),
                "list_comparison_ms": lists,
                "checks": {"same_lists": True},
            }
        files, probe = await seed_files(db, stack, http, data)
        profiles = await directory(stack, http, data[0])
        load = Load(http, data, tls, endpoint)
        await load.samples("warmup", 1)
        await download(http, load.headers[201], files[10])
        async with observers(stack, memory_roles=(*stack.pool_limits, READER)) as snapshot:
            phases = {}
            if options.idle_seconds:
                phases["idle"] = await idle_phase(snapshot, options.idle_seconds)
            for label, file in [
                ("baseline", None),
                *((f"{size}_mib", f) for size, f in files.items()),
            ]:
                phases[label] = {}
                accepted = len(load.accepted)
                try:
                    await phase(
                        snapshot, load, label, profiles, options, file, measured=phases[label]
                    )
                except (Exception, asyncio.CancelledError):
                    # Preserve the incomplete run for diagnostics. Never turn it
                    # into a valid File Delivery comparison or log request bodies.
                    partial = {
                        **chat_config,
                        "backend_sha256": stack.source,
                        "inbox_mode": options.inbox_mode,
                        "file_delivery": reader,
                        "finished_utc": datetime.now(UTC).isoformat(),
                        "checks": {"complete": False},
                        "interrupted_phase": label,
                        "scheduled": options.messages_per_second * options.seconds,
                        "accepted": len(load.accepted) - accepted,
                        "operations_since_warmup": load.operations,
                        "errors": load.errors,
                        "phases": phases,
                    }
                    options.output.write_text(json.dumps(partial, indent=2) + "\n")
                    raise
        await outage(stack, load, files[10])
        await file_rollback(stack, load, files[10], probe)
        async with asyncio.timeout(120):
            queues = await stack.drain()
        small, large = phases["10_mib"], phases["100_mib"]
        growth = {
            role: round(large["rss"][role]["peak_mib"] - small["rss"][role]["peak_mib"], 2)
            for role in (*stack.pool_limits, READER)
        }
        return {
            **chat_config,
            "finished_utc": datetime.now(UTC).isoformat(),
            "backend_sha256": stack.source,
            "inbox_mode": options.inbox_mode,
            "file_delivery": reader,
            "list_comparison_ms": lists,
            "parallel_downloads": options.parallel,
            "idle_seconds": options.idle_seconds,
            "host": {
                "system": platform.system(),
                "release": platform.release(),
                "logical_cpus": os.cpu_count(),
                "machine": platform.machine(),
            },
            "phase_seconds": options.seconds,
            "messages_per_second": options.messages_per_second,
            "searches_per_second": 4,
            "rss_sample_ms": 50,
            "phases": phases,
            "peak_rss_delta_100_minus_10_mib": growth,
            "checks": {
                "same_lists": True,
                "s3_permissions": True,
                "file_rollback_and_grant_removal": True,
                "s3_outage_and_recovery": True,
                "nonmember_denied": True,
                "avatar_lookup_route": True,
                "below_full_payload_growth": max(growth.values()) < options.parallel * 90,
            },
            "queues": queues,
        }


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_inbox_mode(parser)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--messages-per-second",
        type=int,
        default=20,
        help="New text messages per second (default 20)",
    )
    parser.add_argument("--parallel", type=int, choices=range(1, 9), default=3)
    # Each second uses four fresh search sessions, starting at index 20 of 300.
    parser.add_argument("--seconds", type=int, choices=range(1, 61), default=5)
    parser.add_argument("--idle-seconds", type=int, default=0, help="Idle window after warmup")
    parser.add_argument("--lists-only", action="store_true", help="Only compare Inbox and Chat")
    parser.add_argument(
        "--list-samples", type=int, default=40, help="Timed GETs per owner and case"
    )
    options = parser.parse_args(argv)
    if options.messages_per_second < 1:
        parser.error("--messages-per-second must be positive")
    if options.idle_seconds < 0:
        parser.error("--idle-seconds must be non-negative")
    if not 1 <= options.list_samples <= 500:
        parser.error("--list-samples must be between 1 and 500")
    return options


def main():
    options = parse_args()
    report = asyncio.run(measure(options))
    payload = json.dumps(report, indent=2)
    options.output.write_text(payload + "\n")
    print(payload)
    if not all(report["checks"].values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
