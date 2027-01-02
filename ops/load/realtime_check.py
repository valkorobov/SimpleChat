"""Realtime compatibility through Caddy, using only fresh, local sc-load-* projects."""

import argparse
import asyncio
import json
import os
from contextlib import AsyncExitStack, asynccontextmanager
from unittest.mock import patch
from uuid import UUID, uuid4

import access_metrics
import httpx
import realtime_check_dlq
import session_metrics
import websockets
from calls import negotiate, relay
from calls import receive as call_receive
from check_calls_isolation import command, signal
from failures import require, stopped, until
from fixture import HERE, environment
from presence_compat import Pair, account_for, redis, snapshot
from storage_guard import verify_project
from websockets.exceptions import ConnectionClosed, InvalidStatus

CLIENT = "X-SimpleChat-Client"
TICKETS = "/v1/sessions/ws-tickets"
CHANNEL = "simplechat_chat_changes"
READY = {"v": 1, "type": "ready"}


async def receive(ws, seconds=12):
    async with asyncio.timeout(seconds):
        payload = await ws.recv()
    require(isinstance(payload, str), "Binary server frame")
    frame = json.loads(payload)
    require(frame.get("v") == 1, "Unknown version")
    return frame


async def closed(ws, code, seconds=10):
    async with asyncio.timeout(seconds):
        try:
            while True:
                await ws.recv()
        except ConnectionClosed:
            require(ws.close_code == code, f"Closed with {ws.close_code}, expected {code}")


async def quiet(ws):
    try:
        await asyncio.wait_for(ws.recv(), 0.4)
    except TimeoutError:
        return
    raise RuntimeError("Unexpected frame")


class Client(Pair):
    async def ticket(self, user):
        reply = await self.api.post(TICKETS, headers=user)
        require(reply.status_code == 200, f"Ticket status {reply.status_code}")
        return json.dumps({"ticket": reply.json()["ticket"]})

    def connect(self, headers, query=""):
        return websockets.connect(
            self.url + query,
            proxy=None,
            ssl=self.tls,
            additional_headers=headers,
            close_timeout=3,
        )

    @asynccontextmanager
    async def live_socket(self, user, query="", **flags):
        ticket = await self.ticket(user)
        headers = {"Origin": user["Origin"]} if user[CLIENT] == "web" else {CLIENT: "ios"}
        async with self.connect(headers, query) as ws:
            await ws.send(ticket)
            ready = await receive(ws)
            require(ready == READY | flags, f"Unexpected handshake for {query}")
            yield ws

    async def delivery_on(self, ws, *, catchup=False):
        sequence = await self.send()
        expected = {
            "v": 1,
            "type": "chat.changed",
            "chat_id": self.room,
            "last_event_seq": str(sequence),
        }
        async with asyncio.timeout(45 if catchup else 12):
            while True:
                frame = await receive(ws, 45 if catchup else 12)
                if frame["type"] == "ping":
                    await ws.send('{"v":1,"type":"pong"}')
                elif frame == expected:
                    break
                elif catchup and frame.get("chat_id") == self.room:
                    require(
                        int(frame["last_event_seq"]) < sequence,
                        "Unexpected chat sequence",
                    )
                else:
                    require(frame["type"] == "presence.changed", "Unexpected delivery frame")
        await self.recover(sequence)

    async def recover(self, sequence):
        result = await self.api.get(
            self.path + "/events",
            params={"after": sequence - 1, "limit": 100},
            headers=self.right,
        )
        require(result.status_code == 200, f"Catchup status {result.status_code}")
        messages = result.json()["messages"]
        require(
            sum(int(row["created_seq"]) == sequence for row in messages) == 1,
            "Lost or duplicate message",
        )


async def handshake(stack, pair):
    origin = stack.env["SIMPLECHAT_WEB_ORIGIN"]
    ios = {CLIENT: "ios"}
    rejected = [
        {"Origin": "https://invalid.test"},
        {CLIENT: "web"},
        {CLIENT: "invalid"},
        [("Origin", origin), ("Origin", origin)],
        [(CLIENT, "ios"), (CLIENT, "ios")],
    ]
    denials = []
    for index, headers in enumerate(rejected):
        try:
            async with pair.connect(headers):
                raise RuntimeError("Accepted invalid handshake")
        except InvalidStatus as exc:
            denials.append(exc.response.status_code)
            require(
                exc.response.status_code == (400 if index == 3 else 403),
                f"Invalid status {exc.response.status_code}",
            )
    print("Pre-upgrade HTTP", denials, flush=True)
    for payload, code in [
        (b"{}", 1003),
        ("a" * 4097, 1009),
        ("{}", 1008),
        ('{"ticket":9}', 1008),
        ('{"ticket":"test","extra":true}', 1008),
        ('{"ticket":""}', 1008),
        (json.dumps({"ticket": "x" * 1025}), 1008),
        (None, 1013),
    ]:
        async with pair.connect(ios) as ws:
            if payload is not None:
                await ws.send(payload)
            await closed(ws, code)
    for headers, user in [
        ({}, pair.left),
        ({CLIENT: "ios", "Origin": "https://ios.test"}, pair.left),
        ({CLIENT: "web", "Origin": origin}, pair.right),
        ({"Origin": origin}, pair.right),
    ]:
        async with pair.connect(headers) as ws:
            await ws.send(await pair.ticket(user))
            require(await receive(ws) == READY, "Client-specific token rejected")
            await ws.send('{"v":1,"type":"pong"}')
            await closed(ws, 1008)
    for headers, user in [(ios, pair.right), ({"Origin": origin}, pair.left)]:
        async with pair.connect(headers) as ws:
            await ws.send(await pair.ticket(user))
            await closed(ws, 1008)
    token = await pair.ticket(pair.left)

    async def compete():
        async with pair.connect(ios) as ws:
            await ws.send(token)
            try:
                require(await receive(ws) == READY, "Expected ready")
                return 1
            except ConnectionClosed:
                require(ws.close_code == 1008, "Replayed token")
                return 0

    require(
        sum(await asyncio.gather(compete(), compete())) == 1,
        "Ticket was not single use",
    )
    token = await pair.ticket(pair.left)
    sid = UUID(pair.left["X-Session-Id"])
    db = stack.databases["identity"]
    ttl = await db.fetchval(
        "SELECT extract(epoch from max(expires_at)-now()) FROM ws_tickets WHERE session_id=$1",
        sid,
    )
    require(25 < ttl <= 30, "Unexpected WSS ticket TTL")
    await db.execute("UPDATE ws_tickets SET expires_at=now() WHERE session_id=$1", sid)
    async with pair.connect(ios) as ws:
        await ws.send(token)
        await closed(ws, 1008)
    port = await stack.port("api", 8000)
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as gateway:
        for method, path in (
            ("GET", "/internal/stats"),
            ("GET", "/internal/access-stats"),
            ("POST", "/internal/realtime/readers"),
            ("POST", "/internal/realtime/peers"),
            ("POST", "/internal/realtime/typing-peer"),
            ("POST", "/internal/realtime/active"),
        ):
            require(
                (await gateway.request(method, path)).status_code == 404,
                "Internal route exposed through API",
            )
    require(
        (await pair.api.post("/internal/realtime/active", json={"ids": []})).status_code
        in (404, 405),
        "Public active endpoint",
    )


async def hints(stack, pair, outsider):
    before = await access_metrics.counters(stack)
    target = await account_for(stack, pair.left)
    async with (
        pair.live_socket(
            pair.left,
            "?presence=1&calls=1&video=1&rooms=1&typing=1",
            presence=True,
            calls=True,
            video=True,
            group_calls=True,
            typing=True,
        ) as ws,
        pair.live_socket(outsider, "?calls=1&rooms=1", calls=True, group_calls=True) as other,
    ):
        for key in ("user", "presence", "call", "room"):
            await redis(stack, "publish", CHANNEL, f"{key}:{target}")
            require(
                await receive(ws) == {"v": 1, "type": key + ".changed"},
                "Unexpected private frame",
            )
        seq = str(2**63 - 1)
        await redis(stack, "publish", CHANNEL, pair.room + ":" + seq)
        require(
            await receive(ws)
            == {
                "v": 1,
                "type": "chat.changed",
                "chat_id": pair.room,
                "last_event_seq": seq,
            },
            "Sequence lost precision",
        )
        await quiet(other)
    # An empty direct chat must not disclose typing or presence.
    async with pair.live_socket(pair.right, "?video=1") as peer:
        await pair.delivery_on(peer)
    async with pair.live_socket(pair.right, "?typing=1", typing=True) as peer:
        async with pair.live_socket(pair.left, "?typing=1", typing=True) as author:
            command = {"v": 1, "type": "typing", "chat_id": pair.room, "active": True}
            await author.send(json.dumps(command | {"membership_id": str(uuid4())}))
            await quiet(peer)
            await author.send(
                json.dumps(command | {"membership_id": pair.sender["X-Membership-Id"]})
            )
            start = await receive(peer)
            UUID(start["source"])
            require(
                start == command | {"source": start["source"]},
                "Typing disclosed extra data",
            )
        require(
            await receive(peer) == start | {"active": False},
            "Typing not stopped on close",
        )
    async with pair.live_socket(pair.left, "?presence=1", presence=True) as ws:
        require((await snapshot(pair.api, pair.right))[pair.room] is None, "Missing online peer")
        require(await receive(ws, 15) == {"v": 1, "type": "ping"}, "Missing ping")
        await ws.send('{"v":1,"type":"pong"}')
        await ws.send('{"v":1,"type":"pong"}')
        await closed(ws, 1008)
    counts = session_metrics.delta(before, await access_metrics.counters(stack))
    _, problems = access_metrics.routing(counts, stack.access_owner, "hints")
    require(not problems, f"Unexpected access traffic: {problems}")
    for method in access_metrics.CLIENTS:
        require(counts[f"{stack.access_owner}_{method}"] > 0, f"No {method} RPC")


async def switch_access(stack, owner):
    verify_project(stack)
    print(f"Switching access checks to {owner}", flush=True)
    stack.env["SIMPLECHAT_CHAT_ACCESS_OWNER"] = owner
    for caller in ("realtime", "presence"):
        await stack.compose("run", "--rm", "-T", "--no-deps", caller, "-check-access")
    await stack.compose("up", "-d", "--wait", "--no-deps", "--no-build", "presence", "realtime")
    stack.access_owner = owner
    stack.realtime_metadata = await stack.verify_realtime()
    await stack.verify_readers()


async def revoked(stack, pair, users):
    for update, user in zip(
        ("generation=generation+1", "revoked_at=now()", "access_expires_at=now()"),
        users,
        strict=True,
    ):
        async with pair.live_socket(user) as ws:
            await stack.databases["identity"].execute(
                f"UPDATE sessions SET {update} WHERE id=$1", UUID(user["X-Session-Id"])
            )
            await closed(ws, 1008, 7)


async def memberships(stack, pair, second):
    """Keep both devices connected across member removal and rejoin."""
    api = pair.api
    member = await account_for(stack, pair.right)
    sid = UUID(second["X-Session-Id"])
    db = stack.databases["identity"]
    await db.execute("UPDATE sessions SET account_id=$1 WHERE id=$2", member, sid)
    await pair.send()
    result = await api.post(
        "/v1/chats/group",
        headers=pair.left,
        json={"title": "Synthetic", "description": "Load"},
    )
    group = result.raise_for_status().json()
    room = group["chat_id"]
    path = "/v1/chats/" + room
    owner = pair.left | {"X-Membership-Id": group["membership_id"]}

    async def join():
        offered = await api.post(path + "/invites", headers=owner, json={"account_id": str(member)})
        invite = offered.raise_for_status().json()["invite_id"]
        accepted = await api.post(f"/v1/group-invites/{invite}/accept", headers=pair.right)
        return accepted.raise_for_status().json()["membership_id"]

    async def expect(ws, target, seq, forbidden=None):
        async with asyncio.timeout(12):
            while True:
                hint = await receive(ws)
                if hint == {"v": 1, "type": "user.changed"}:
                    continue
                require(hint["type"] == "chat.changed", "Unexpected membership hint")
                if hint["chat_id"] == target and hint["last_event_seq"] == seq:
                    return
                require(hint["last_event_seq"] != forbidden, "Removed member received hint")

    old = await join()
    async with pair.live_socket(pair.right) as one, pair.live_socket(second) as two:
        await redis(stack, "publish", CHANNEL, room + ":901")
        for ws in (one, two):
            await expect(ws, room, "901")
        removed = await api.delete(path + "/members/" + str(member), headers=owner)
        require(removed.status_code == 204, "Member removal")
        # A visible chat is a barrier for the hint that must not be delivered.
        await redis(stack, "publish", CHANNEL, room + ":902")
        await redis(stack, "publish", CHANNEL, pair.room + ":903")
        for ws in (one, two):
            await expect(ws, pair.room, "903", forbidden="902")
        hidden = await api.get(path + "/events?after=0", headers=pair.right)
        require(hidden.status_code == 404, "Chat history still visible after removal")
        require(await join() != old, "Reused former membership")
        stale = await api.patch(
            path + "/preferences",
            headers=pair.right | {"X-Membership-Id": old},
            json={"muted": True},
        )
        require(stale.status_code == 409, "Stale membership retained permissions")
        await redis(stack, "publish", CHANNEL, room + ":904")
        for ws in (one, two):
            await expect(ws, room, "904", forbidden="902")
        await db.execute("UPDATE sessions SET revoked_at=now() WHERE id=$1", sid)
        await closed(two, 1008, 7)
        await redis(stack, "publish", CHANNEL, room + ":905")
        await expect(one, room, "905")

    async with (
        pair.live_socket(pair.left, "?presence=1", presence=True),
        pair.live_socket(pair.right, "?presence=1", presence=True),
    ):
        block = "/v1/blocks/" + str(member)
        require((await snapshot(api, pair.left))[pair.room] is None, "Missing peer")
        (await api.put(block, headers=pair.left)).raise_for_status()
        for user in (pair.left, pair.right):
            require(pair.room not in await snapshot(api, user), "Blocked presence disclosed")
        (await api.delete(block, headers=pair.left)).raise_for_status()
        require((await snapshot(api, pair.left))[pair.room] is None, "Missing restored peer")


async def failures(stack, pair):
    async def restored():
        try:
            async with pair.live_socket(pair.right):
                return True
        except (ConnectionClosed, InvalidStatus, RuntimeError, httpx.HTTPError):
            return False

    await until(restored)
    async with pair.live_socket(pair.right) as ws:
        print("Stopping Session", flush=True)
        async with stopped(stack, "session"):
            await closed(ws, 1013)
    await until(restored)

    print("Stopping Identity", flush=True)
    async with pair.live_socket(pair.right) as ws, stopped(stack, "identity"):
        result = await pair.api.post(TICKETS, headers=pair.right)
        require(result.status_code in (502, 503), "Ticket while Identity unavailable")
        await checked_hint(stack, pair, ws)
    await until(restored)

    owner = stack.access_owner
    other = "chat-read" if owner == "chat" else "chat"
    print(f"Stopping {owner} (access owner)", flush=True)
    async with (
        pair.live_socket(pair.right, "?typing=1", typing=True) as ws,
        pair.live_socket(pair.left, "?typing=1", typing=True) as sender,
        stopped(stack, owner),
    ):
        await sender.send(
            json.dumps(
                {
                    "v": 1,
                    "type": "typing",
                    "chat_id": pair.room,
                    "membership_id": pair.sender["X-Membership-Id"],
                    "active": True,
                }
            )
        )
        result = await pair.api.get("/v1/presence", headers=pair.left)
        require(result.status_code == 503, "Access failure returned a presence snapshot")
        await quiet(ws)
        await redis(stack, "publish", CHANNEL, pair.room + ":3")
        await closed(ws, 1013)
    await until(restored)

    print(f"Stopping {other} (unused for access)", flush=True)
    async with pair.live_socket(pair.right) as ws, stopped(stack, other):
        require(pair.room in await snapshot(pair.api, pair.right), "Lost presence")
        await checked_hint(stack, pair, ws)
    await until(restored)

    print("Stopping Presence", flush=True)
    async with (
        pair.live_socket(pair.right, "?presence=1", presence=True) as ws,
        stopped(stack, "presence"),
    ):
        await pair.delivery_on(ws)
        require(await receive(ws, 15) == {"v": 1, "type": "ping"}, "Missing ping")
        await ws.send('{"v":1,"type":"pong"}')
        await pair.delivery_on(ws)
    await until(restored)

    print("Stopping Redis", flush=True)
    port = await stack.port("realtime", 8000)
    async with (
        httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as api,
        pair.live_socket(pair.right) as ws,
        stopped(stack, "redis"),
    ):
        await closed(ws, 1013)
        require((await api.get("/health")).status_code == 503, "Healthy without Redis")
    await until(restored)

    print("Stopping Kafka", flush=True)
    async with pair.live_socket(pair.right) as ws:
        async with stopped(stack, "kafka"):
            sequence = await pair.send()
            await pair.recover(sequence)
        async with asyncio.timeout(90):
            while True:
                frame = await receive(ws, 90)
                if frame.get("chat_id") == pair.room and frame.get("last_event_seq") == str(
                    sequence
                ):
                    break

    # Stopping PostgreSQL invalidates all of the fixture's SQL observers.
    print("Stopping PostgreSQL", flush=True)
    async with pair.live_socket(pair.right) as ws, stopped(stack, "db"):
        await closed(ws, 1013)
    await until(restored)
    async with pair.live_socket(pair.right) as ws:
        await pair.delivery_on(ws)


async def checked_hint(stack, pair, ws):
    # Wait longer than the required revalidation interval, then force a readers check.
    await asyncio.sleep(3)
    await redis(stack, "publish", CHANNEL, pair.room + ":3")
    require(
        await receive(ws)
        == {
            "v": 1,
            "type": "chat.changed",
            "chat_id": pair.room,
            "last_event_seq": "3",
        },
        "Lost a valid subscription",
    )


@asynccontextmanager
async def connected_call(caller):
    api = caller.api
    await caller.send()
    left, right = str(uuid4()), str(uuid4())
    outgoing = await command(
        api,
        caller.left,
        "/v1/calls",
        left,
        chat_id=caller.room,
        membership_id=caller.sender["X-Membership-Id"],
    )
    cid = outgoing.raise_for_status().json()["call"]["call_id"]
    path = "/v1/calls/" + cid
    async with AsyncExitStack() as resources:
        (await command(api, caller.right, path + "/accept", right)).raise_for_status()
        sockets = []
        for user, endpoint in ((caller.left, left), (caller.right, right)):
            reply = await command(api, user, path + "/ticket", endpoint)
            ticket = reply.raise_for_status().json()["ticket"]
            ws = await signal(resources, caller.url.removesuffix("events"), caller.tls, ticket)
            await call_receive(ws, "ready")
            sockets.append(ws)
        a, b = sockets
        generation = await negotiate(a, b)

        async def running():
            while True:
                await relay(a, b, "ice", generation, candidate="test-a")
                await relay(b, a, "ice", generation, candidate="test-b")
                await asyncio.sleep(1)

        async def check_current():
            for user, endpoint in ((caller.left, left), (caller.right, right)):
                reply = await api.get(
                    "/v1/calls/current", headers=user | {"X-Call-Endpoint": endpoint}
                )
                require(
                    reply.raise_for_status().json()["call"]["call_id"] == cid,
                    "Call did not survive restart",
                )

        async with asyncio.TaskGroup() as group:
            heartbeat = group.create_task(running())
            try:
                await check_current()
                yield check_current
            finally:
                heartbeat.cancel()
        (await command(api, caller.left, path + "/end", left)).raise_for_status()


async def drain(ws):
    try:
        while True:
            frame = await receive(ws, 120)
            if frame["type"] == "ping":
                await ws.send('{"v":1,"type":"pong"}')
    except ConnectionClosed:
        return


async def restart(stack, pair, caller):
    query = "?presence=1&typing=1&calls=1"
    flags = {"presence": True, "typing": True, "calls": True}
    async with connected_call(caller) as check_current:
        print("Restarting Realtime", flush=True)
        letter = await realtime_check_dlq.seed(stack, pair.room)
        async with (
            pair.live_socket(pair.left, query, **flags) as ios,
            pair.live_socket(pair.right, query, **flags) as web,
            asyncio.TaskGroup() as group,
        ):
            group.create_task(drain(ios))
            group.create_task(drain(web))
            change = group.create_task(stack.restart_realtime())
            sequences = [await pair.send() for _ in range(50)]
            # Leave real changes for both clients
            # to recover after the old sockets have closed.
            async with asyncio.timeout(120):
                await asyncio.gather(ios.wait_closed(), web.wait_closed())
            sequences += [await pair.send() for _ in range(50)]
            await change
        async with (
            pair.live_socket(pair.left, query, **flags),
            pair.live_socket(pair.right, query, **flags) as web,
        ):
            await check_current()
            for user in (pair.left, pair.right):
                require(
                    (await snapshot(pair.api, user))[pair.room] is None,
                    "Missing online peer",
                )
            result = await pair.api.get(
                pair.path + "/events",
                params={"after": sequences[0] - 1, "limit": 100},
                headers=pair.right,
            )
            messages = result.raise_for_status().json()["messages"]
            actual = [int(msg["created_seq"]) for msg in messages]
            require(
                sorted(actual) == sequences and len(set(actual)) == 100,
                "Incomplete HTTP recovery",
            )
            await pair.delivery_on(web, catchup=True)
        print("Showing and replaying encrypted dead letter", flush=True)
        async with pair.live_socket(pair.right) as web:
            await realtime_check_dlq.replay(stack, letter)
            require(
                await receive(web)
                == {
                    "v": 1,
                    "type": "chat.changed",
                    "chat_id": pair.room,
                    "last_event_seq": str(2**63 - 1),
                },
                "Missing replayed hint",
            )


async def check(options):
    with patch.dict(
        os.environ,
        LOAD_SESSION="go",
        LOAD_CHAT_ACCESS=options.access_owner,
        LOAD_CHAT_READ="both",
        LOAD_PROFILE_OWNER="profile",
    ):
        async with (
            environment(
                None,
                inbox_mode="v1",
                typing=True,
                calls=True,
                realtime_probe=True,
                access_probe=True,
            ) as (_, data, tls, endpoint, stack),
            httpx.AsyncClient(
                base_url="https://" + endpoint, verify=tls, timeout=15, trust_env=False
            ) as api,
        ):
            verify_project(stack)
            db = stack.databases["identity"]
            require(
                await db.fetchval("SELECT count(*) FROM accounts") == 1000,
                "Expected load fixture",
            )
            stack.command += ["-f", str(HERE / "realtime_check.yaml")]
            await stack.compose("up", "-d", "--wait", "--no-deps", "calls", "realtime")
            p = Client(data, api, tls, endpoint, 2)
            await db.execute(
                "UPDATE sessions SET client='web' WHERE id=$1",
                UUID(p.right["X-Session-Id"]),
            )
            p.right.update(
                {
                    CLIENT: "web",
                    "Origin": stack.env["SIMPLECHAT_WEB_ORIGIN"],
                    "X-CSRF-Protection": "1",
                    "Cookie": "__Host-sc-access="
                    + p.right.pop("Authorization").removeprefix("Bearer "),
                }
            )
            print("WSS handshake, single-use tickets and malformed frames", flush=True)
            await handshake(stack, p)
            print("Private hints, typing, chat and presence", flush=True)
            await hints(stack, p, data[0][31])
            if options.switch_access:
                other = "chat-read" if stack.access_owner == "chat" else "chat"
                for owner, index in ((other, 12), (options.access_owner, 16)):
                    await switch_access(stack, owner)
                    await hints(stack, Client(data, api, tls, endpoint, index), data[0][31])
            print("Revocation, rotation, expiry", flush=True)
            await revoked(stack, p, data[0][32:35])
            print("Two devices, member removal, rejoin and blocking", flush=True)
            await memberships(stack, Client(data, api, tls, endpoint, 8), data[0][40])
            if options.restart:
                await restart(stack, p, Client(data, api, tls, endpoint, 4))
            if options.failures:
                await failures(stack, p)
            print("Realtime passed", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--failures", action="store_true")
    parser.add_argument("--restart", action="store_true")
    parser.add_argument("--access-owner", choices=("chat", "chat-read"), default="chat")
    parser.add_argument("--switch-access", action="store_true", help="Switch and roll back")
    asyncio.run(check(parser.parse_args()))
