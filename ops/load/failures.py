"""Inject faults only into a new synthetic Compose project. Never accepts a target."""

import argparse
import asyncio
import json
from contextlib import asynccontextmanager
from time import monotonic
from uuid import UUID, uuid4

import httpx
import websockets
from admission import capture, measurement
from fixture import HERE, add_inbox_mode, environment, verify_inbox_mode
from reads import READER, download, seed_files


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


async def until(check):
    async with asyncio.timeout(90):
        while True:
            if value := await check():
                return value
            await asyncio.sleep(0.5)


@asynccontextmanager
async def stopped(stack, *services):
    await stack.compose("stop", "--timeout", "4", *services)
    try:
        yield
    finally:
        await stack.compose("start", "--wait", *services)


async def recreate_peer(stack, service):
    await stack.compose("up", "-d", "--wait", "--no-deps", "--force-recreate", service)


@asynccontextmanager
async def legacy_peer(stack, service, image):
    """Run just one side of the private API from a local pre-v2 image."""
    current = await stack.compose("images", "--quiet", service)
    original = stack.command
    try:
        stack.command = [*original, "-f", str(HERE / "legacy-inbox.yaml")]
        stack.env["LOAD_LEGACY_INBOX"] = image
        await recreate_peer(stack, service)
        actual = await stack.compose("images", "--quiet", service)
        require(current and actual and current != actual, f"Expected an older {service} image")
        yield
    finally:
        stack.command = original
        stack.env.pop("LOAD_LEGACY_INBOX", None)
        await recreate_peer(stack, service)
        require(await stack.compose("images", "--quiet", service) == current, "Image not restored")


async def verify_inbox_protocols(stack, api, reader, expected, legacy_image):
    key = "SIMPLECHAT_INBOX_SNAPSHOT"
    requested = stack.env[key]
    saved = "/v1/chats?include_saved=true"
    with_saved = (await api.get(saved, headers=reader)).raise_for_status().json()

    async def compare():
        # First read after restarting Inbox uses cold memory, the second is warm.
        for route, baseline in (("/v1/chats", expected), (saved, with_saved)):
            result = await api.get(route, headers=reader)
            require(
                result.status_code == 200 and result.json() == baseline,
                f"List changed during snapshot rollout ({stack.env[key]}, {route})",
            )

    async def switch(mode):
        stack.env[key] = mode
        await recreate_peer(stack, "inbox")
        await verify_inbox_mode(stack, mode)

    try:
        if legacy_image:
            stack.env[key] = "v1"
            async with legacy_peer(stack, "inbox", legacy_image):
                await compare()
            await verify_inbox_mode(stack, "v1")
        elif requested != "v1":
            await switch("v1")
        await compare()
        for mode in ("v2", "v2-preview", "v2", "v1"):
            await switch(mode)
            await compare()
        if legacy_image:
            # Only downgrade Chat after Inbox has gone back to the original protocol.
            async with legacy_peer(stack, "chat", legacy_image):
                await compare()
            await compare()
            print("Old Inbox with new Chat and new Inbox with old Chat passed", flush=True)
    finally:
        if stack.env[key] != requested:
            await switch(requested)
    await compare()
    print("Inbox v1, v2, v2-preview and reverse rollout passed", flush=True)


async def verify_rollback(stack, api, reader, profile, inbox):
    """Prove that the legacy handlers serve the same data with both new owners off."""
    overrides = {"SIMPLECHAT_PROFILE_OWNER": "identity", "SIMPLECHAT_INBOX_OWNER": "chat"}
    original = {key: stack.env.get(key) for key in overrides}
    cache = stack.databases["inbox"]
    account = UUID(profile["account_id"])

    async def recreate():
        await stack.compose(
            "up", "-d", "--wait", "--no-deps", "--force-recreate", "identity", "chat", "api"
        )

    async def compare():
        for path, expected in (
            ("/v1/me", profile),
            ("/v1/profiles/by-username/" + profile["username"], profile),
            ("/v1/chats", inbox),
        ):
            result = await api.get(path, headers=reader)
            require(result.status_code == 200 and result.json() == expected, "Rollback mismatch")

    try:
        stack.env.update(overrides)
        await recreate()
        async with stopped(stack, "profile", "inbox"):
            await cache.execute("DELETE FROM inbox_counts WHERE account_id=$1", account)
            await compare()
    finally:
        for key, value in original.items():
            if value is None:
                stack.env.pop(key, None)
            else:
                stack.env[key] = value
        await recreate()
    await compare()
    require(
        await cache.fetchval("SELECT count(*) FROM inbox_counts WHERE account_id=$1", account)
        == len(inbox["items"]),
        "Inbox did not refill the cold counters after owner rollback",
    )
    print("Profile and Inbox rollback and return to new owners passed", flush=True)


@asynccontextmanager
async def legacy_writer(stack, image):
    # There must never be two owners of the visit database or the Redis leases.
    await stack.compose("stop", "realtime")
    await stack.compose("stop", "presence")
    original = stack.command
    stack.command = [*original, "-f", str(HERE / "legacy-realtime.yaml")]
    stack.env["LOAD_LEGACY_REALTIME"] = image
    try:
        await stack.compose("up", "--wait", "-d", "--no-deps", "--force-recreate", "realtime")
        yield
    finally:
        await stack.compose("stop", "realtime")
        stack.command = original
        del stack.env["LOAD_LEGACY_REALTIME"]
        await stack.compose("start", "--wait", "presence")
        await stack.compose("up", "--wait", "-d", "--no-deps", "--force-recreate", "realtime")


async def outages(stack, db, data, tls, endpoint, legacy, legacy_inbox):
    headers, chats, _, members = data
    path = "/v1/chats/" + chats[1]
    sender = headers[200] | {"X-Membership-Id": str(members[1, 200])}
    reader = headers[201]

    async with httpx.AsyncClient(
        base_url="https://" + endpoint, verify=tls, trust_env=False, timeout=10
    ) as api:

        @asynccontextmanager
        async def socket(*, presence=False):
            async def connect():
                ticket = await api.post("/v1/sessions/ws-tickets", headers=reader)
                ws = await websockets.connect(
                    "wss://" + endpoint + "/v1/events" + ("?presence=1" if presence else ""),
                    ssl=tls,
                    additional_headers={"X-SimpleChat-Client": "ios"},
                    proxy=None,
                )
                await ws.send(json.dumps({"ticket": ticket.raise_for_status().json()["ticket"]}))
                try:
                    ready = json.loads(await asyncio.wait_for(ws.recv(), 12))
                    require(ready["type"] == "ready", "WSS handshake")
                    require(bool(ready.get("presence")) == presence, "Presence negotiation")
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

        async def wait_hint(ws, message=None):
            async with asyncio.timeout(90):
                while True:
                    hint = json.loads(await ws.recv())
                    if hint.get("type") == "ping":
                        await ws.send('{"v":1,"type":"pong"}')
                        if message is None:
                            return
                    if (
                        message is not None
                        and hint.get("type") == "chat.changed"
                        and hint["chat_id"] == chats[1]
                        and int(hint["last_event_seq"]) >= int(message["created_seq"])
                    ):
                        return

        await stack.compose("stop", "notifications")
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
            command = await db.fetchval(
                """SELECT event_id FROM service_outbox
                   WHERE topic='notification.commands.v1' AND kind='push.message'
                     AND payload->>'message_id'=$1""",
                first["message_id"],
            )
            require(command, "No pending push command during Kafka outage")
            started = monotonic()
            await stack.compose("start", "--wait", "kafka")
            await wait_hint(ws, first)
            print(f"Kafka restart to WSS hint: {monotonic() - started:.2f} s", flush=True)

            async def applied():
                return await stack.databases["notifications"].fetchval(
                    """SELECT EXISTS(SELECT 1 FROM service_inbox
                       WHERE consumer='notifications.v1' AND event_id=$1)""",
                    command,
                )

            require(not await applied(), "Stopped consumer applied a new command")
            started = monotonic()
            await stack.compose("start", "notifications")
            await until(applied)
            print(f"Notifications restart to inbox: {monotonic() - started:.2f} s", flush=True)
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
        print("Kafka outbox, Redis disconnect, HTTP catch-up and WSS reconnect passed", flush=True)

        if stack.write_mode != "off":
            # Chat Write must commit and replay a send while the only outbox
            # publisher is down. Neither row may land in a writer-only mailbox.
            before = await capture(stack, diagnostics=True)
            async with stopped(stack, "chat"):
                message = await send()
                pending = await db.fetch(
                    """
                    SELECT owner, kind, event_id FROM service_outbox
                     WHERE payload->>'entity_id'=$1 OR payload->>'message_id'=$1
                    """,
                    message["message_id"],
                )
                require(
                    len(pending) == 2
                    and {row["kind"] for row in pending} == {"chat.changed", "push.message"}
                    and all(row["owner"] == "sc_chat" for row in pending),
                    "Missing or misrouted outbox records while Chat was stopped",
                )
            after = await capture(stack, diagnostics=True)
            require(measurement(before, after)["admitted"] == 2, "Wrong sender during outage")
            push = next(row["event_id"] for row in pending if row["kind"] == "push.message")
            await until(
                lambda: stack.databases["notifications"].fetchval(
                    "SELECT EXISTS(SELECT FROM service_inbox WHERE consumer='notifications.v1' AND event_id=$1)",
                    push,
                )
            )
            await until(
                lambda: db.fetchval(
                    "SELECT NOT EXISTS(SELECT FROM service_outbox WHERE event_id=ANY($1::uuid[]))",
                    [row["event_id"] for row in pending],
                )
            )
            print("Go send, retry and pending events survived Python publisher restart", flush=True)

        async def read(route, user=reader):
            return (await api.get(route, headers=user)).raise_for_status().json()

        profile = await read("/v1/me")
        require(profile["username"] == "load0201", "Unexpected synthetic profile")
        lookalike = await api.get("/v1/profiles/by-username/avatar", headers=reader)
        require(
            lookalike.status_code == 404 and lookalike.json().get("code") == "profile_not_found",
            "The exact profile route was intercepted by the avatar wildcard",
        )
        async with socket(presence=True) as ws:
            online = [{"chat_id": chats[1], "online": True, "last_seen_at": None}]
            require((await read("/v1/presence", headers[200]))["items"] == online, "Not online")
            async with stopped(stack, "presence"):
                status = await api.get("/v1/presence", headers=headers[200])
                require(status.status_code == 503, "Missing Presence did not return 503")
                # Exercise a failed renewal before delivering through the original socket.
                await wait_hint(ws)
                await wait_hint(ws, await send())
            visits = stack.databases["realtime"]
            restored_at = await visits.fetchval("SELECT clock_timestamp()")
            await wait_hint(ws)
            await wait_hint(ws, await send())
            # A still-valid Redis entry from before the outage is not proof of recovery.
            await until(
                lambda: visits.fetchval(
                    "SELECT last_seen_at > $2 FROM account_presence WHERE account_id=$1",
                    UUID(profile["account_id"]),
                    restored_at,
                )
            )
            require((await read("/v1/presence", headers[200]))["items"] == online, "No recovery")
        print("Presence outage, live WSS, fresh pong and durable visit passed", flush=True)

        if legacy:

            async def verify_writer():
                async with socket(presence=True) as ws:
                    current = await read("/v1/presence", headers[200])
                    require(current["items"] == online, "Wrong status after writer change")
                    await wait_hint(ws, await send())

            async with legacy_writer(stack, legacy):
                await verify_writer()
            await verify_writer()
            print("Visit ownership returned to legacy Realtime and back to Presence", flush=True)

        files, _ = await seed_files(db, stack, api, data, sizes=(1,))
        attachment = files[1]
        async with socket() as ws:
            for service, route in (
                ("profile", "/v1/me"),
                (READER, attachment[0]),
                ("inbox", "/v1/chats"),
            ):
                require((await api.get(route, headers=reader)).status_code == 200, service)
                async with stopped(stack, service):
                    unavailable = await api.get(route, headers=reader)
                    require(unavailable.status_code in {502, 503}, f"Fault not visible: {service}")
                    message = await send()
                    await wait_hint(ws, message)
                    if service == READER:
                        inbox = await read("/v1/chats")
                        history = await read(path + "/messages?limit=10")
                        require(inbox["items"] and history["items"], "Reads interrupted by outage")
                if service == READER:
                    await download(api, reader, attachment)
                else:
                    require((await api.get(route, headers=reader)).status_code == 200, service)
        print("Profile, File Delivery and Inbox outages preserved message delivery", flush=True)

        inbox = await read("/v1/chats")
        require(
            len(inbox["items"]) == 1
            and inbox["items"][0]["last_message"]["message_id"] == message["message_id"],
            "Inbox did not recover the latest authorized message",
        )
        # A lock forces the same timeout as an unresponsive projection database.
        # Both endpoints must still serve the owner's current response.
        for owner, table, route, expected in (
            ("profile", "public_profiles", "/v1/me", profile),
            ("inbox", "inbox_counts", "/v1/chats", inbox),
        ):
            projection = stack.databases[owner]
            async with projection.transaction():
                await projection.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
                require(await read(route) == expected, f"Projection fallback failed: {owner}")
        async with stopped(stack, stack.env["SIMPLECHAT_INBOX_SNAPSHOT_OWNER"]):
            denied = await api.get("/v1/chats", headers=reader)
            require(denied.status_code == 503, "Inbox returned data without Chat authorization")
        require(await read("/v1/chats") == inbox, "Inbox changed after restarting Chat")
        print("Projection timeouts and fail-closed Chat access passed", flush=True)
        await verify_inbox_protocols(stack, api, reader, inbox, legacy_inbox)
        await verify_rollback(stack, api, reader, profile, inbox)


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
    identity = stack.databases["identity"]
    account = await identity.fetchval("SELECT account_id FROM profiles WHERE username='load0999'")
    require(account, "Missing synthetic DLQ account")
    await db.execute("""
        ALTER TABLE chat_profiles ADD CONSTRAINT temporary_failure
        CHECK (display_name <> 'private-dlq-marker')
    """)
    ids = []
    for name in ("private-dlq-marker", "newer"):
        ids.append(
            await identity.fetchval(
                """
            WITH changed AS (
                UPDATE profiles SET display_name=$2 WHERE account_id=$1
                RETURNING username, display_name, profile_version
            )
            INSERT INTO service_outbox(owner,topic,key,kind,payload)
            SELECT 'sc_identity','identity.events.v1',$1,'profile.changed',to_jsonb(changed)
            FROM changed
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
        await db.fetchval("SELECT display_name FROM chat_profiles WHERE account_id=$1", account)
        == "newer",
        "Late replay overwrote a newer projection",
    )
    print(
        "Poison event, encrypted DLQ, later event and idempotent replay passed",
        flush=True,
    )


async def main(legacy, fetch_wait_ms, inbox_mode, legacy_inbox):
    async with environment(1.0, fetch_wait_ms=fetch_wait_ms, inbox_mode=inbox_mode) as (
        db,
        data,
        tls,
        endpoint,
        stack,
    ):
        await outages(stack, db, data, tls, endpoint, legacy, legacy_inbox)
        await alert(stack, initial=True)
        await poison(stack, db)
        await alert(stack)
        print("Prometheus DeadLetterPublished firing", flush=True)
        async with asyncio.timeout(120):
            await stack.drain()
        print("All groups caught up")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_inbox_mode(parser)
    parser.add_argument("--fetch-wait-ms", type=int, choices=(500, 1000, 2000))
    parser.add_argument("--legacy-realtime-image", help="Local pre-split backend image")
    parser.add_argument("--legacy-inbox-image", help="Local pre-snapshot-v2 backend image")
    args = parser.parse_args()
    asyncio.run(
        main(
            args.legacy_realtime_image, args.fetch_wait_ms, args.inbox_mode, args.legacy_inbox_image
        )
    )
