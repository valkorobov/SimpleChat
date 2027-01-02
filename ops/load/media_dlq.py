"""Replay encrypted records in an isolated Go Media project only."""

import asyncio
import json
from uuid import uuid4

from failures import require, until
from storage_guard import verify_project

# Only the disposable Chat process needs a producer. Use the broker's
# acknowledged positions to distinguish this run from earlier DLQ records.
# All three messages target the same partition. The third is a progress marker.
PUBLISH = """
import asyncio, json, os, sys
from datetime import UTC, datetime
from uuid import uuid4
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from simplechat.bootstrap.dead_letters import TOPIC, Letter

async def run():
    brokers = os.environ["SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS"]
    if brokers != "kafka:9092":
        raise RuntimeError("Expected fixture Kafka")
    asset, event, upload, barrier = sys.argv[1:]
    commands = "media.commands.v1"
    def command(key, identifier):
        return json.dumps({
            "event_id": identifier, "topic": commands, "kind": "media.delete", "key": key,
            "created_at": datetime.now(UTC).isoformat(),
            "payload": {"upload_id": upload, "private": False, "incoming": False},
        }).encode()

    async with AIOKafkaProducer(bootstrap_servers=brokers, compression_type=None) as producer:
        bad = await producer.send_and_wait(commands, b"private-unparseable", key=asset.encode())
        failed = await producer.send_and_wait(
            commands, command(asset, event), key=asset.encode(), partition=bad.partition
        )
        await producer.send_and_wait(
            commands, command(barrier, str(uuid4())), key=barrier.encode(), partition=bad.partition
        )

    wanted = {bad.offset: ("invalid_record", 1), failed.offset: ("handler_failed", 3)}
    letters = {}
    async with AIOKafkaConsumer(
        TOPIC, bootstrap_servers=brokers, group_id=None, enable_auto_commit=False,
        auto_offset_reset="earliest",
    ) as reader, asyncio.timeout(45):
        async for record in reader:
            source = Letter.model_validate_json(record.value).source
            if (source.group, source.topic, source.partition) != ("media", commands, bad.partition):
                continue
            if source.offset not in wanted:
                continue
            if wanted[source.offset] != (source.reason, source.attempts):
                raise RuntimeError("Unexpected Media failure classification")
            if any(m.encode() in (record.key or b"") + record.value
                   for m in (asset, event, upload, "private-unparseable")):
                raise RuntimeError("Media DLQ leaked the original command")
            letters[source.reason] = [record.partition, record.offset, source.model_dump(mode="json")]
            if len(letters) == len(wanted):
                print(json.dumps(letters))
                return

asyncio.run(run())
"""


def guard(stack):
    verify_project(stack)
    require(
        stack.storage
        and stack.media_pilot
        and not stack.reference_state
        and not stack.storage_meta["cleaned"],
        "Media DLQ check needs a live disposable Media project",
    )


async def inbox(db, event):
    return await db.fetchval(
        "SELECT count(*) FROM service_inbox WHERE consumer='media' AND event_id=$1", event
    )


async def finished(db, asset):
    return await db.fetchval(
        """SELECT kind='media.deleted' AND lease IS NULL AND available_at IS NULL
           FROM media_jobs WHERE id=$1""",
        asset,
    )


async def quarantine(stack):
    guard(stack)
    db = stack.databases["media"]
    require(
        await db.fetchval("SELECT current_database()='media_db' AND current_user='simplechat'"),
        "Expected the fixture's Media database",
    )
    asset, event, upload, barrier = (uuid4() for _ in range(4))
    # Reject only the randomly generated asset. This forces a rollback of the
    # preceding inbox marker, then allows the unchanged message to be replayed.
    await db.execute(
        f"ALTER TABLE media_jobs ADD CONSTRAINT media_pilot_refusal CHECK (id <> '{asset}'::uuid) NOT VALID"
    )
    try:
        letters = json.loads(
            await stack.compose(
                "exec",
                "-T",
                "chat",
                "python",
                "-c",
                PUBLISH,
                *map(str, (asset, event, upload, barrier)),
            )
        )
        await until(lambda: finished(db, barrier))
        require(
            not await inbox(db, event)
            and not await db.fetchval("SELECT 1 FROM media_jobs WHERE id=$1", asset),
            "Failed Media command left partial effects",
        )
    finally:
        await db.execute("ALTER TABLE media_jobs DROP CONSTRAINT media_pilot_refusal")
    return asset, event, letters


async def cli(stack, action, letter):
    guard(stack)
    partition, offset, source = letter
    output = await stack.compose(
        "exec",
        "-T",
        "media",
        "/usr/local/bin/media",
        "dlq",
        action,
        "media",
        str(partition),
        str(offset),
    )
    first, *extra = output.splitlines()
    require(
        json.loads(first) == {"action": action, "source": source}
        and extra == (["Replayed or already applied"] if action == "replay" else []),
        "Unexpected DLQ metadata or unsafe CLI output",
    )


async def check_dlq(stack):
    """Verify that the Go CLI shows metadata and replays a quarantined command once."""
    guard(stack)
    db = stack.databases["media"]
    asset, event, letters = await quarantine(stack)
    for letter in letters.values():
        await cli(stack, "show", letter)
    require(not await inbox(db, event), "DLQ show changed the Media inbox")
    await cli(stack, "replay", letters["handler_failed"])
    await until(lambda: finished(db, asset))
    marker = await db.fetchval("SELECT xmin::text FROM media_jobs WHERE id=$1", asset)
    await cli(stack, "replay", letters["handler_failed"])
    require(
        await inbox(db, event) == 1
        and await db.fetchval("SELECT xmin::text FROM media_jobs WHERE id=$1", asset) == marker,
        "Media replay was not idempotent",
    )
    await asyncio.wait_for(stack.drain(), 120)
    return {
        "show": True,
        "replay": True,
        "invalid_record_attempts": 1,
        "handler_failed_attempts": 3,
        "idempotent": True,
    }
