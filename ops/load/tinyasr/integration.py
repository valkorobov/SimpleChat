"""Exercise user-initiated transcription against the guarded, disposable Pi stack."""

import argparse
import asyncio
import shutil
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

# Only generated M4A fixtures are staged. As in reads.seed_files(), the isolated
# S3 probe writes prepared objects and Chat Write binds them over HTTP.
STAGE = """
import sys
from pathlib import Path
from simplechat.media.infrastructure.storage import Storage
store = Storage.from_env()
for pair in sys.argv[1:]:
    asset, seconds = pair.split(':')
    data = Path('/inputs/voice-' + seconds + '.m4a').read_bytes()
    store.put('objects/' + asset + '/content', data, 'audio/mp4')
"""
DURATIONS = [5, 30, 30, 30, 30, 30, 30, 30, 30, 30, 300]


def check(value, reason):
    if not value:
        raise RuntimeError(reason)


async def prepare(stack, report):
    from read_metrics import observers

    check(report["connections"] == 102 and stack.reference_state, "Expected guarded 102 WSS")
    # These synthetic sessions otherwise expire during the 300-second case.
    await stack.databases["identity"].execute(
        "UPDATE sessions SET access_expires_at = now() + interval '60 minutes'"
    )
    async with observers(stack, memory_roles=()) as snapshot:
        before, _ = await snapshot(cpu_only=True)
        start = time.monotonic()
        await asyncio.sleep(30)
        after, _ = await snapshot(cpu_only=True)
        report["idle_off_cpu_pct"] = round(
            sum(after[k] - before[k] for k in before) / (time.monotonic() - start) / 10000, 3
        )
    print("Starting isolated transcription service", flush=True)
    await stack.compose("up", "-d", "--wait", "--build", "transcription")
    quota = await stack.compose("exec", "-T", "transcription", "cat", "/sys/fs/cgroup/cpu.max")
    limit, period = quota.split()
    check(int(limit) / int(period) == 0.75, "Unexpected ASR CPU quota")
    report["quota"] = quota


def stage_files(source, staged):
    sizes = {}
    staged.chmod(0o755)
    for length in sorted(set(DURATIONS)):
        path = source / f"voice-{length}.m4a"
        check(path.is_file() and not path.is_symlink(), "Invalid test file")
        sizes[length] = path.stat().st_size
        check(0 < sizes[length] < 4 * 1024**2, "Invalid test file")
        target = staged / path.name
        shutil.copyfile(path, target)
        target.chmod(0o644)
    return sizes


async def seed(stack, db, data, client):
    headers, chats, _, members = data
    # Use one existing private conversation. Staging finishes before opening WSS.
    readers = [headers[u] | {"X-Membership-Id": str(members[1, u])} for u in (200, 201)]
    page = await client.get("chats", headers=headers[201])
    check(
        page.status_code == 200 and page.json()["capabilities"]["voice_transcription"],
        "Missing capability",
    )
    assets = [(uuid4(), length) for length in DURATIONS]
    # The standalone pilot uses a private SELinux label. Relabel only a
    # temporary copy of the three generated clips, never its original folder.
    with TemporaryDirectory(prefix="sc-media-voices-") as directory:
        staged = Path(directory)
        source = stack.backend.parent.parent / "pilot" / "voices"
        sizes = await asyncio.to_thread(stage_files, source, staged)
        await stack.compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "-v",
            f"{staged}:/inputs:ro,Z",
            "media-probe",
            "python",
            "-c",
            STAGE,
            *(f"{asset}:{length}" for asset, length in assets),
        )
    messages = []
    for asset, length in assets:
        await db.execute(
            """
            INSERT INTO media_assets(id,upload_id,owner_id,chat_id,membership_id,name,kind,
                    size,mime,status,created_at,available_at,content_type,content_size,
                    has_preview,input_removed,removed,duration,waveform)
            SELECT $1,gen_random_uuid(),account_id,chat_id,id,'voice.m4a','voice',
                   $2,'audio/mp4','ready',now(),now(),'audio/mp4',$2,false,true,false,
                   $3,to_jsonb(array_fill(8,ARRAY[48])) FROM memberships WHERE id=$4
            """,
            asset,
            sizes[length],
            float(length),
            members[1, 200],
        )
        sent = await client.post(
            f"chats/{chats[1]}/messages",
            headers=readers[0],
            json={"kind": "voice", "asset_id": str(asset), "client_message_id": str(uuid4())},
        )
        check(sent.status_code == 201, f"Voice binding failed: HTTP {sent.status_code}")
        messages.append(UUID(sent.json()["message_id"]))
    path = f"messages/{messages[0]}/transcription"
    for method in ("GET", "POST"):
        denied = await client.request(
            method,
            path,
            headers=headers[299] | {"X-Membership-Id": str(members[50, 299])},
            json={} if method == "POST" else None,
        )
        check(denied.status_code == 404, f"Unexpected outsider status {denied.status_code}")
    return messages, readers


def intersect(bounds, clock, started, finished):
    left, right = (point / 1e6 + clock["offset_us"] / 1e6 for point in bounds)
    return round(max(0, min(right, finished) - max(left, started)), 3)


async def recognize(client, readers, message):
    path = f"messages/{message}/transcription"
    before = time.monotonic()
    status = await client.get(path, headers=readers[0])
    check(
        status.status_code == 200 and status.json().get("state") == "absent",
        f"Expected absent state: HTTP {status.status_code}",
    )
    initial = await asyncio.gather(*(client.post(path, headers=h, json={}) for h in readers))
    for response in initial:
        check(response.status_code == 202, f"Enqueue failed: HTTP {response.status_code}")
    polls = 0
    while True:
        await asyncio.sleep(3)
        response = await client.get(path, headers=readers[1])
        polls += 1
        check(response.status_code == 200, f"Status failed: HTTP {response.status_code}")
        row = response.json()
        if row["state"] not in ("queued", "running"):
            break
    check(row["state"] == "ready" and row.get("text"), "Expected a completed transcription")
    wall = time.monotonic() - before
    begin = time.monotonic()
    cached = await client.post(path, headers=readers[0], json={})
    check(cached.status_code == 200 and cached.json() == row, "Unexpected result reuse")
    return {
        "wall_s": round(wall, 3),
        "reuse_ms": round((time.monotonic() - begin) * 1000, 2),
        "polls": polls,
    }


async def timings(db, message):
    row = await db.fetchrow(
        """
       SELECT EXTRACT(EPOCH FROM started_at)::float8 AS start,
              EXTRACT(EPOCH FROM finished_at)::float8 AS finish,
              EXTRACT(EPOCH FROM started_at-created_at)::float8 AS waiting, attempts
       FROM voice_transcriptions WHERE message_id=$1 AND state='ready'""",
        message,
    )
    check(row and row["attempts"] == 1, "Duplicate or missing ASR run")
    return row


async def integrated(window, report, stack, db, data, client, close):
    messages, readers = await seed(stack, db, data, client)
    report["voice_count"] = len(messages)
    report["smoke"] = await asyncio.wait_for(recognize(client, readers, messages[0]), 120)
    await timings(db, messages[0])
    print("Both readers and cache OK", report["smoke"], flush=True)
    deleted = await client.delete(f"messages/{messages[0]}", headers=readers[0])
    check(deleted.status_code in (200, 204), f"Delete failed: HTTP {deleted.status_code}")
    check(
        not await db.fetchval(
            "SELECT EXISTS (SELECT FROM voice_transcriptions WHERE message_id=$1)", messages[0]
        ),
        "Deleted text retained",
    )
    after = await client.get(f"messages/{messages[0]}/transcription", headers=readers[1])
    check(after.status_code == 404, "Deleted text still accessible")
    report["smoke"]["deleted"] = True
    await stack.drain()
    await window("idle", "idle", 30)
    await window("connect", "connect", 45)
    await window("stable", "stable", 60)
    for i, phase in enumerate(("A", "B", "B", "A") * 3):
        name = phase + str(i // 2 + 1)
        if phase == "A":
            result = await window(name, "mixed", 60, rate=5)
        else:
            message = messages[i // 2 + 1]

            async def during_window(message=message):
                # Allow the generator to enter the window before enqueuing audio.
                await asyncio.sleep(4)
                return await recognize(client, readers, message)

            async with asyncio.TaskGroup() as group:
                run = group.create_task(asyncio.wait_for(during_window(), 180))
                result = await window(name, "mixed", 60, rate=5)
            row = await timings(db, message)
            epoch = time.time() - time.monotonic()
            overlap = intersect(
                result["bounds"], report["clock"], row["start"] - epoch, row["finish"] - epoch
            )
            result["transcription"] = run.result() | {
                "wait_s": round(row["waiting"], 3),
                "job_s": round(row["finish"] - row["start"], 3),
                "overlap_s": overlap,
            }
            print(name, result["transcription"], flush=True)
            if overlap <= 0:
                result["errors"]["deferred"] = 1
        for op in ("list", "history"):
            if result["operations"].get(op, {}).get("200") != 60:
                result["errors"]["incomplete_" + op] = 1
    await close(db, report)
    print("Continuous queue, no chat traffic", flush=True)
    report["queue"] = await asyncio.wait_for(
        asyncio.gather(*(recognize(client, readers, message) for message in messages[7:9])), 300
    )
    for message in messages[7:9]:
        await timings(db, message)
    # The third message is a fresh single-job latency measurement after drain.
    report["single"] = await asyncio.wait_for(recognize(client, readers, messages[9]), 180)
    print("Five-minute recording", flush=True)
    report["long"] = await asyncio.wait_for(recognize(client, readers, messages[10]), 600)
    await timings(db, messages[10])
    await window("idle_after", "idle", 30)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from presence_pilot import run

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--python", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--offline-arm64", action="store_true")
    parser.set_defaults(series=["transcription"], block=1, connections=102, record_errors=True)
    sys.exit(run(parser.parse_args()))
