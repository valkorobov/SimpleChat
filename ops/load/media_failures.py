"""Destructive fault checks scoped to a disposable local Media pilot project."""

import argparse
import asyncio
import json
import os
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from uuid import uuid4

from media_pilot import CLAMD, CONTROL, integrity_after_delay, list_objects, project, save
from media_workload import Upload, check
from reads import require
from storage_guard import verify_project


def disposable(stack):
    verify_project(stack)
    require(
        stack.storage and stack.media_pilot and not stack.reference_state,
        "Media fault tests require the local pilot project",
    )


async def stop_worker(stack):
    disposable(stack)
    await stack.compose("stop", "--timeout", "15", "media")
    require(
        not await stack.compose("ps", "--status", "running", "-q", "media"),
        "Media is still running",
    )


@asynccontextmanager
async def outage(stack, service, *, pause=False):
    disposable(stack)
    require(service in ("media", "clamav", "minio", "kafka"), "Unexpected fault target")
    try:
        if pause:
            await stack.compose("pause", service)
        else:
            await stack.compose("stop", "--timeout", "15", service)
        yield
    finally:
        if pause:
            await stack.compose("unpause", service)
        else:
            await stack.compose("start", service)


async def until(db, sql, *args):
    async with asyncio.timeout(60):
        while True:
            if await db.fetchval(sql, *args):
                return
            await asyncio.sleep(0.2)


async def queued(client):
    grant = await client.start(CONTROL)
    await client.put(grant, CONTROL)
    state = await client.complete(grant)
    require(state["status"] == "processing", "Missing pending upload")
    return Upload(CONTROL, grant)


async def finish(client, row):
    async with asyncio.timeout(120):
        require((await client.wait(row.grant))["status"] == "ready", "Lost upload after recovery")
    await client.verify(row)


async def blocked(client, stack, row):
    # A transient failure must leave a durable unleased retry, without an accepted file.
    await until(
        stack.databases["media"],
        """
        SELECT kind='media.process' AND lease IS NULL AND available_at>now()
        FROM media_jobs WHERE id=$1
    """,
        row.asset,
    )
    require(
        await client.db.fetchval(
            "SELECT status='processing' FROM media_assets WHERE id=$1", row.asset
        ),
        "Failed job was marked complete",
    )


async def restart_with_backlog(client, stack):
    """Carry a pending database retry and Kafka command across a worker restart."""
    print("ClamAV outage and restart with pending jobs", flush=True)
    async with outage(stack, "clamav"):
        retry = await queued(client)
        await blocked(client, stack, retry)
        require(
            f"objects/{retry.asset}/content" not in await list_objects(stack),
            "Content was prepared without a scanner",
        )
        await stop_worker(stack)
        pending = await queued(client)
        require(
            not await stack.databases["media"].fetchval(
                "SELECT EXISTS(SELECT FROM media_jobs WHERE id=$1)", pending.asset
            ),
            "Second consumer detected",
        )
    await stack.compose("exec", "-T", "chat", "python", "-c", CLAMD)
    await stack.compose(
        "up", "-d", "--wait", "--force-recreate", "--no-deps", "--no-build", "media"
    )
    require(
        await stack.verify_image("media") == stack.media_metadata["media_image"],
        "Media image changed during restart",
    )
    await finish(client, pending)
    await finish(client, retry)
    await asyncio.wait_for(stack.drain(), 120)


async def cancel_in_flight(client, stack):
    print("Cancel during scan", flush=True)
    async with outage(stack, "clamav", pause=True):
        row = await queued(client)
        db = stack.databases["media"]
        await until(db, "SELECT lease IS NOT NULL FROM media_jobs WHERE id=$1", row.asset)
        check(
            await client.http.delete(
                f"/v1/uploads/{row.grant['upload_id']}", headers=client.headers
            ),
            204,
        )
        await until(
            db,
            "SELECT kind='media.delete' AND lease IS NOT NULL FROM media_jobs WHERE id=$1",
            row.asset,
        )
    await until(
        client.db, "SELECT removed AND status='cancelled' FROM media_assets WHERE id=$1", row.asset
    )
    objects = await list_objects(stack)
    require(
        not any(k.startswith(f"objects/{row.asset}/") for k in objects), "Leaked cancelled content"
    )
    require(f"incoming/{row.grant['upload_id']}" in objects, "Premature staging deletion")


async def storage_interruption(client, stack):
    print("MinIO outage", flush=True)
    # Complete must still be able to HEAD the uploaded object. Keep the Go
    # consumer paused until MinIO goes offline, then let the job fail and retry.
    async with AsyncExitStack() as release:
        async with outage(stack, "media", pause=True):
            row = await queued(client)
            await release.enter_async_context(outage(stack, "minio"))
        await blocked(client, stack, row)
    await finish(client, row)
    await asyncio.wait_for(stack.drain(), 120)


async def kafka_interruption(client, stack):
    print("Kafka outage", flush=True)
    async with outage(stack, "kafka"):
        row = await queued(client)
        await until(
            client.db,
            "SELECT EXISTS(SELECT FROM service_outbox WHERE key=$1 AND kind='media.process')",
            row.asset,
        )
    await finish(client, row)
    await asyncio.wait_for(stack.drain(), 120)


async def database_interruption(client, stack):
    print("Media database outage", flush=True)
    disposable(stack)
    db = stack.databases["media"]
    require(
        await db.fetchval("SELECT current_database()='media_db' AND current_user='simplechat'"),
        "Unexpected Media database",
    )
    # Keep the fixture's administrative connection open for rollback. Other
    # databases and logins in the isolated project remain available.
    try:
        await client.db.execute("ALTER DATABASE media_db ALLOW_CONNECTIONS false")
        await db.execute("""
            SELECT pg_terminate_backend(pid) FROM pg_stat_activity
            WHERE datname=current_database() AND usename='sc_media'
        """)
        row = await queued(client)
        await asyncio.sleep(2)
        require(
            not await db.fetchval("SELECT EXISTS(SELECT FROM media_jobs WHERE id=$1)", row.asset),
            "Unavailable database accepted a job",
        )
    finally:
        await client.db.execute("ALTER DATABASE media_db ALLOW_CONNECTIONS true")
    await finish(client, row)
    await asyncio.wait_for(stack.drain(), 120)


async def replay(client, stack, row):
    print("Replay a completed job after restart", flush=True)
    db = stack.databases["media"]
    before = await client.db.fetchval(
        "SELECT count(*) FROM service_inbox WHERE consumer='chat-media'"
    )
    key = uuid4()
    previous = await db.fetchval("SELECT payload FROM media_jobs WHERE id=$1", row.asset)
    for _ in range(2):
        await client.db.execute(
            """
            INSERT INTO service_outbox(owner,event_id,topic,key,kind,payload)
            VALUES('sc_chat',$1,'media.commands.v1',$2,'media.process',$3::jsonb)
        """,
            key,
            row.asset,
            json.dumps(
                {
                    "upload_id": row.grant["upload_id"],
                    "kind": "file",
                    "mime": row.sample.mime,
                    "size": len(row.sample.data),
                    "suffix": "",
                }
            ),
        )
        await asyncio.wait_for(stack.drain(), 90)
        require(
            await db.fetchval("SELECT payload FROM media_jobs WHERE id=$1", row.asset) == previous,
            "Replayed command changed the result",
        )
        count = await client.db.fetchval(
            "SELECT count(*) FROM service_inbox WHERE consumer='chat-media'"
        )
        require(count == before + 1, "Duplicate or lost result during replay")
    await client.download(row)


async def run(args, result):
    from media_dlq import check_dlq

    async with project(
        images=args.images,
        skip_build=True,
        signatures=args.signatures,
        record=result["project"],
    ) as (client, stack):
        control = await client.upload(CONTROL)
        await client.verify(control)
        await asyncio.wait_for(stack.drain(), 90)
        await restart_with_backlog(client, stack)
        result["restart_with_backlog"] = True
        await replay(client, stack, control)
        result["replay"] = True
        for label, check_case in (
            ("cancel", cancel_in_flight),
            ("minio", storage_interruption),
            ("kafka", kafka_interruption),
            ("db", database_interruption),
        ):
            await check_case(client, stack)
            result[label] = True
        result["dlq"] = await check_dlq(stack)
        await client.download(control)
        if not args.quick:
            print("Waiting for the retention deadline", flush=True)
            result["retention"] = await integrity_after_delay(client, stack, control)
        result["drain"] = await asyncio.wait_for(stack.drain(), 120)
    require(result["project"].get("cleaned"), "Project cleanup not confirmed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--images", type=Path, required=True)
    parser.add_argument("--skip-build", action="store_true", help="Always required by this test")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--signatures", default=os.getenv("LOAD_MEDIA_SIGNATURES"))
    parser.add_argument("--quick", action="store_true", help="Omit the 11-minute retention check")
    args = parser.parse_args()
    if not args.signatures or not args.skip_build:
        parser.error("Provide LOAD_MEDIA_SIGNATURES and --skip-build with cached images")
    result = {"project": {}, "complete": False}
    try:
        asyncio.run(asyncio.wait_for(run(args, result), timeout=1250))
        result["complete"] = True
    except BaseException as exc:
        result["error"] = type(exc).__name__
        raise
    finally:
        save(args.output, result)


if __name__ == "__main__":
    main()
