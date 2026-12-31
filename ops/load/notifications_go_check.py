"""Verify Go Notifications before and after a restart on one fresh, isolated Compose project."""

import argparse
import asyncio
import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from failures import recreate_peer, require, until
from fixture import environment
from notifications_http_check import http_check
from session_check import guard


async def check_service(stack):
    await stack.verify_notifications_image()
    # This project must never dispatch a notification outside the fixture.
    await stack.compose(
        "exec",
        "-T",
        "notifications",
        "sh",
        "-ec",
        'test -z "$SIMPLECHAT_APNS_KEY_FILE" && test "$SIMPLECHAT_WEB_PUSH_MODE" = off',
    )


@dataclass(frozen=True)
class Message:
    account: UUID
    event: UUID = field(default_factory=uuid4)
    message: UUID = field(default_factory=uuid4)
    membership: UUID = field(default_factory=uuid4)


async def publish(stack, *commands):
    # Keep one key and one transaction for tests that rely on Kafka partition order.
    await stack.databases["chat"].executemany(
        """INSERT INTO service_outbox(owner,event_id,topic,key,kind,payload)
           VALUES('sc_chat',$1,'notification.commands.v1',$2,'push.message',$3::jsonb)""",
        [
            (
                cmd.event,
                cmd.account,
                json.dumps(
                    {
                        "message_id": str(cmd.message),
                        "membership_id": str(cmd.membership),
                    }
                ),
            )
            for cmd in commands
        ],
    )


async def applied(db, cmd):
    return await db.fetchval(
        """SELECT EXISTS(SELECT FROM service_inbox
           WHERE consumer='notifications.v1' AND event_id=$1)""",
        cmd.event,
    )


async def job(db, cmd):
    return await db.fetchval(
        """SELECT j.id FROM push_jobs j JOIN push_devices d ON d.id=j.device_id
           WHERE j.message_id=$1 AND j.membership_id=$2 AND d.account_id=$3
             AND d.channel='apns' AND j.attempts=0 AND j.lease IS NULL""",
        cmd.message,
        cmd.membership,
        cmd.account,
    )


async def deliver(stack, account, *, registered=True):
    db = stack.databases["notifications"]
    cmd = Message(account)
    await publish(stack, cmd)
    await until(lambda: applied(db, cmd))
    require(bool(await job(db, cmd)) == registered, "Unexpected APNs queue after delivery")
    return cmd


async def register(stack, session, account):
    await stack.databases["notifications"].execute(
        """INSERT INTO push_devices(id,account_id,session_id,digest,ciphertext,preview_version)
           VALUES(gen_random_uuid(),$1,$2,$3,$4,1)""",
        account,
        session,
        secrets.token_bytes(32),
        secrets.token_bytes(64),
    )


async def duplicate(stack, cmd):
    chat, db = stack.databases["chat"], stack.databases["notifications"]
    await until(
        lambda: chat.fetchval(
            "SELECT NOT EXISTS(SELECT FROM service_outbox WHERE event_id=$1)", cmd.event
        )
    )
    # Simulate a completed job. A UNIQUE(device_id,message_id) constraint alone
    # would not prevent another send if the consumer forgot its inbox marker.
    require(
        await db.execute("DELETE FROM push_jobs WHERE message_id=$1", cmd.message) == "DELETE 1",
        "Missing job before redelivery",
    )
    barrier = Message(cmd.account)
    await publish(stack, cmd, barrier)
    await until(lambda: applied(db, barrier))
    require(await job(db, barrier) and not await job(db, cmd), "Duplicate delivery requeued a push")


async def revoke(stack, session, account):
    identity, db = stack.databases["identity"], stack.databases["notifications"]
    await register(stack, session, account)
    cmd = await deliver(stack, account)
    async with identity.transaction():
        # Exercise the real session.revoked trigger and publisher.
        await identity.execute("SET LOCAL ROLE sc_identity")
        await identity.execute("SET LOCAL simplechat.service='identity'")
        await identity.execute("UPDATE sessions SET revoked_at=now() WHERE id=$1", session)
        event = await identity.fetchval(
            """SELECT event_id FROM service_outbox WHERE key=$1 AND kind='session.revoked'
               AND payload->>'session_id'=$2""",
            account,
            str(session),
        )
        require(event, "Missing session revocation event")
    await until(
        lambda: db.fetchval(
            "SELECT 1 FROM service_inbox WHERE consumer='notifications.v1' AND event_id=$1", event
        )
    )
    require(
        not await db.fetchval("SELECT 1 FROM push_devices WHERE session_id=$1", session)
        and not await db.fetchval("SELECT 1 FROM push_jobs WHERE message_id=$1", cmd.message),
        "Revoked session retained its device or pending job",
    )
    await deliver(stack, account, registered=False)


READ_DLQ = """
import asyncio, json, os, sys
from aiokafka import AIOKafkaConsumer
from simplechat.bootstrap.dead_letters import Letter, TOPIC

async def inspect():
    async with AIOKafkaConsumer(
        TOPIC, bootstrap_servers=os.environ["SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS"],
        group_id=None, enable_auto_commit=False, auto_offset_reset="earliest",
    ) as consumer:
        async with asyncio.timeout(30):
            async for record in consumer:
                if any(marker.encode() in (record.key or b"") + record.value for marker in sys.argv[1:]):
                    raise RuntimeError("Unsealed Notifications dead letter")
                source = Letter.model_validate_json(record.value).source
                if source.group == "notifications.v1" and source.topic == "notification.commands.v1":
                    if source.reason != "handler_failed" or source.attempts != 3:
                        raise RuntimeError("Unexpected dead letter reason or retry count")
                    print(json.dumps([record.partition, record.offset]))
                    return

asyncio.run(inspect())
"""


async def replay(stack, cmd, position):
    db = stack.databases["notifications"]
    before = await applied(db, cmd)
    for action in ("show", "replay"):
        output = await stack.compose(
            "exec",
            "-T",
            "notifications",
            "/usr/local/bin/notifications",
            "dlq",
            action,
            "notifications.v1",
            *map(str, position),
        )
        require(
            json.loads(output.splitlines()[0])["action"] == action
            and all(
                str(value) not in output for value in (cmd.account, cmd.message, cmd.membership)
            ),
            "Unexpected or unsafe DLQ output",
        )
        if action == "show":
            require(await applied(db, cmd) == before, "DLQ show mutated the inbox")
    require(await applied(db, cmd) and await job(db, cmd), "Replay did not restore the push job")


async def poison(stack, account):
    db = stack.databases["notifications"]
    failed, barrier = Message(account), Message(account)
    # A local, synthetic constraint makes exactly one command permanently fail.
    await db.execute(
        f"ALTER TABLE push_jobs ADD CONSTRAINT temporary_failure CHECK(message_id <> '{failed.message}'::uuid)"
    )
    try:
        await publish(stack, failed, barrier)
        await until(lambda: applied(db, barrier))
        require(
            not await applied(db, failed) and not await job(db, failed) and await job(db, barrier),
            "Failed transaction left partial effects or blocked the next command",
        )
    finally:
        await db.execute("ALTER TABLE push_jobs DROP CONSTRAINT temporary_failure")
    position = json.loads(
        await stack.compose(
            "exec", "-T", "chat", "python", "-c", READ_DLQ, str(account), str(failed.message)
        )
    )
    await replay(stack, failed, position)
    return failed, position


async def compare(stack, api, data):
    await guard(stack)
    await check_service(stack)
    identity, db = stack.databases["identity"], stack.databases["notifications"]
    sessions = [UUID(h["X-Session-Id"]) for h in data[0][205:208]]
    empty, active, cancelled = [
        await identity.fetchval("SELECT account_id FROM sessions WHERE id=$1", sid)
        for sid in sessions
    ]
    before = await http_check(stack, api, data)
    await deliver(stack, empty, registered=False)
    await register(stack, sessions[1], active)
    baseline = await deliver(stack, active)
    redelivery = await deliver(stack, active)
    failed, position = await poison(stack, active)
    saved = {cmd: await job(db, cmd) for cmd in (baseline, failed)}

    await recreate_peer(stack, "notifications")
    await check_service(stack)
    await http_check(stack, api, data, before)
    await duplicate(stack, redelivery)
    await replay(stack, failed, position)
    for cmd, job_id in saved.items():
        require(job_id and await job(db, cmd) == job_id, "Restart or replay lost or replaced a job")
    await deliver(stack, active)
    await revoke(stack, sessions[2], cancelled)
    return {
        "backend_sha256": stack.source,
        **stack.notifications_metadata,
        "http": ["before_restart", "after_restart"],
        "deduplication": True,
        "revocation": True,
        "dlq_replay": True,
    }


async def check():
    with patch.dict(
        os.environ,
        LOAD_CHAT_READ="both",
        LOAD_SESSION="go",
        LOAD_INBOX_IMPL="python",
        LOAD_CHAT_WORKERS="1",
        LOAD_CHAT_SEND_CONCURRENCY="4",
        LOAD_SESSION_WORKLOAD="standard",
    ):
        async with (
            environment(None, inbox_mode="v1", write_features=True) as (
                _,
                data,
                tls,
                endpoint,
                stack,
            ),
            httpx.AsyncClient(
                base_url="https://" + endpoint,
                verify=tls,
                trust_env=False,
                headers={"Accept-Encoding": "identity"},
                timeout=15,
            ) as api,
        ):
            return await compare(stack, api, data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = json.dumps(asyncio.run(check()), indent=2)
    if args.output:
        args.output.write_text(report + "\n")
    print(report)
