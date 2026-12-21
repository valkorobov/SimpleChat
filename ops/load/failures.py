"""Inject faults only into a new synthetic Compose project. Never accepts a target."""

import asyncio
import json
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import httpx
import websockets
from fixture import environment


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


async def until(check):
    async with asyncio.timeout(90):
        while True:
            if value := await check():
                return value
            await asyncio.sleep(0.5)


async def outages(stack, db, data, tls, endpoint):
    headers, chats, _, members = data
    path = "/v1/chats/" + chats[1]
    sender = headers[200] | {"X-Membership-Id": str(members[1, 200])}
    reader = headers[201]

    async with httpx.AsyncClient(
        base_url="https://" + endpoint, verify=tls, trust_env=False, timeout=10
    ) as api:

        @asynccontextmanager
        async def socket():
            async def connect():
                ticket = await api.post("/v1/sessions/ws-tickets", headers=reader)
                ws = await websockets.connect(
                    "wss://" + endpoint + "/v1/events",
                    ssl=tls,
                    additional_headers={"X-SimpleChat-Client": "ios"},
                    proxy=None,
                )
                await ws.send(
                    json.dumps({"ticket": ticket.raise_for_status().json()["ticket"]})
                )
                try:
                    require(
                        json.loads(await ws.recv())["type"] == "ready", "WSS handshake"
                    )
                    return ws
                except websockets.ConnectionClosed:
                    await ws.close()
                    return None

            client = await until(connect)
            try:
                yield client
            finally:
                await client.close()

        async def send():
            body = {
                "client_message_id": str(uuid4()),
                "kind": "text",
                "text": "synthetic",
            }
            write = await api.post(path + "/messages", headers=sender, json=body)
            require(write.status_code == 201, "Message not accepted")
            retry = await api.post(path + "/messages", headers=sender, json=body)
            require(
                retry.status_code == 200 and retry.json() == write.json(),
                "Retry mismatch",
            )
            return write.json()

        async def wait_hint(ws, message):
            async with asyncio.timeout(90):
                while True:
                    hint = json.loads(await ws.recv())
                    if (
                        hint.get("type") == "chat.changed"
                        and hint["chat_id"] == chats[1]
                        and int(hint["last_event_seq"]) >= int(message["created_seq"])
                    ):
                        return

        async with socket() as ws:
            await stack.compose("stop", "kafka")
            first = await send()
            require(
                await db.fetchval(
                    "SELECT count(*) FROM service_outbox WHERE topic='chat.events.v1'"
                )
                > 0,
                "No pending event during Kafka outage",
            )
            await stack.compose("start", "--wait", "kafka")
            await wait_hint(ws, first)
            await stack.compose("stop", "redis")
            await asyncio.wait_for(ws.wait_closed(), timeout=25)
            require(ws.close_code == 1013, "Expected explicit resync")
            second = await send()
            delta = await api.get(
                path + "/events?after=" + str(first["created_seq"]), headers=reader
            )
            require(
                [m["message_id"] for m in delta.raise_for_status().json()["messages"]]
                == [second["message_id"]],
                "HTTP recovery lost a change",
            )
            await stack.compose("start", "--wait", "redis")
        async with socket() as ws:
            await wait_hint(ws, await send())
    print(
        "Kafka outbox, retries, Redis disconnect, HTTP catch-up and WSS reconnect passed",
        flush=True,
    )


async def alert(stack, *, initial=False):
    # Kafka offsets are sampled every ten seconds. Require a zero baseline
    # before injection, then the actual evaluated rule, independent of logs.
    await stack.compose(
        "exec",
        "-T",
        "identity",
        "python",
        "-c",
        """
import httpx,time,sys
baseline = sys.argv[1] == "True"
with httpx.Client(base_url="http://prometheus:9090/api/v1/", trust_env=False) as api:
    for _ in range(60):
        if baseline:
            rows=api.get("query",params={"query":'kafka_partition_current_offset_ratio{topic="delivery.dlq.v1"}'}).raise_for_status().json()["data"]["result"]
            if len(rows)==3 and all(float(r['value'][1])==0 for r in rows):
                break
        else:
            rules=api.get("alerts").raise_for_status().json()["data"]["alerts"]
            if any(r['labels']['alertname']=='DeadLetterPublished' and r['state']=='firing' for r in rules):
                print("DeadLetterPublished firing")
                break
        time.sleep(1)
    else:
        raise TimeoutError("Missing DLQ metrics or alert")
""",
        str(initial),
    )


async def poison(stack, db):
    # Both records use one Kafka key and partition. The first fails a temporary
    # constraint in the synthetic projection. The second must still be applied.
    account = uuid4()
    await db.execute("""
        ALTER TABLE chat_profiles ADD CONSTRAINT temporary_failure
        CHECK (display_name <> 'private-dlq-marker')
    """)
    ids = []
    for name in ("private-dlq-marker", "newer"):
        ids.append(
            await stack.databases["identity"].fetchval(
                """
            INSERT INTO service_outbox(owner,topic,key,kind,payload)
            VALUES('sc_identity','identity.events.v1',$1,'profile.changed',
              jsonb_build_object('username','synthetic','display_name',$2::text))
            RETURNING event_id
        """,
                account,
                name,
            )
        )
    await until(
        lambda: db.fetchval(
            "SELECT 1 FROM chat_profiles WHERE account_id=$1 AND display_name='newer'",
            account,
        )
    )
    require(
        not await db.fetchval(
            "SELECT 1 FROM service_inbox WHERE event_id=$1 AND consumer='chat.profiles.v1'",
            ids[0],
        ),
        "Failed transaction left an inbox marker",
    )
    await db.execute("ALTER TABLE chat_profiles DROP CONSTRAINT temporary_failure")
    read = """
import asyncio,json,os
from aiokafka import AIOKafkaConsumer
from simplechat.bootstrap.dead_letters import TOPIC, Letter
async def inspect():
    async with AIOKafkaConsumer(TOPIC,bootstrap_servers=os.environ['SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS'],
            group_id=None,enable_auto_commit=False,auto_offset_reset='earliest') as consumer:
        async with asyncio.timeout(30):
            async for record in consumer:
                if b'private-dlq-marker' in record.value:
                    raise RuntimeError('Unsealed dead letter')
                letter=Letter.model_validate_json(record.value)
                if letter.source.group=='chat.profiles.v1':
                    print(json.dumps([record.partition,record.offset,letter.source.attempts]))
                    return
asyncio.run(inspect())
"""
    partition, offset, attempts = json.loads(
        await stack.compose("exec", "-T", "chat", "python", "-c", read)
    )
    require(attempts == 3, "Unexpected retry count")
    for action in ("show", "replay", "replay"):
        await stack.compose(
            "exec",
            "-T",
            "chat",
            "python",
            "-m",
            "simplechat.bootstrap.replay",
            action,
            "chat.profiles.v1",
            str(partition),
            str(offset),
        )
    require(
        await db.fetchval(
            """
        SELECT count(*) FROM service_inbox WHERE consumer='chat.profiles.v1' AND event_id=ANY($1::uuid[])
    """,
            [UUID(str(i)) for i in ids],
        )
        == 2,
        "Replay was not applied exactly once in Chat",
    )
    require(
        await db.fetchval(
            "SELECT display_name FROM chat_profiles WHERE account_id=$1", account
        )
        == "newer",
        "Late replay overwrote a newer projection",
    )
    print(
        "Poison event, encrypted DLQ, later event and idempotent replay passed",
        flush=True,
    )


async def main():
    async with environment(1.0) as (db, data, tls, endpoint, stack):
        await outages(stack, db, data, tls, endpoint)
        await alert(stack, initial=True)
        await poison(stack, db)
        await alert(stack)
        print("Prometheus DeadLetterPublished firing", flush=True)
        async with asyncio.timeout(120):
            await stack.drain()
        print("All groups caught up")


if __name__ == "__main__":
    asyncio.run(main())
