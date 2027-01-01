"""Verify Go Presence with both session owners in an isolated Compose project."""

import argparse
import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import session_metrics
import websockets
from chat_write_parity import response_headers
from failures import recreate_peer, require, stopped, until
from fixture import BACKEND, HERE, environment
from session_check import guard

SNAPSHOT = "/v1/presence"
RPC = "/internal/presence/"
HINT = {"v": 1, "type": "presence.changed"}
PREFIX = "simplechat:{presence}:"
VISIT = "SELECT last_seen_at FROM account_presence WHERE account_id=$1"


def timestamp(value):
    stamp = datetime.fromisoformat(value)
    require(stamp.tzinfo is not None, "Naive timestamp")
    return stamp


def items(response):
    body = response.json()
    require(set(body) == {"items", "server_time"}, "Snapshot fields")
    now = timestamp(body["server_time"])
    result = {}
    for item in body["items"]:
        require(set(item) == {"chat_id", "online", "last_seen_at"}, "Private fields")
        key = str(UUID(item["chat_id"]))
        require(key not in result, "Duplicate chat")
        last = item["last_seen_at"]
        require(item["online"] is (last is None), "Inconsistent status")
        result[key] = None if last is None else timestamp(last)
        require(last is None or result[key] <= now, "Visit in the future")
    return result


async def snapshot(api, user):
    return items((await api.get(SNAPSHOT, headers=user)).raise_for_status())


async def public(stack, api, headers, owner, index):
    db = stack.databases["identity"]
    web, ios = headers[0], headers[2]
    ids = [UUID(h["X-Session-Id"]) for h in (web, ios)]
    query = "SELECT last_user_activity_at FROM sessions WHERE id=ANY($1::uuid[]) ORDER BY id"
    await db.execute(
        "UPDATE sessions SET last_user_activity_at=now()-interval '5 minutes' WHERE id=ANY($1::uuid[])",
        ids,
    )
    old = await db.fetch(query, ids)
    before = await session_metrics.counters(stack)
    cases = [
        (web, 200),
        (ios, 200),
        (web | {"Origin": "https://invalid.test"}, 403),
        (web | {"Authorization": "Bearer invalid"}, 403),
        (ios | {"Origin": stack.env["SIMPLECHAT_WEB_ORIGIN"]}, 403),
        (ios | {"Authorization": "Bearer invalid"}, 401),
        (ios | {"X-Session-Id": str(uuid4())}, 401),
        (ios | {"X-Session-Id": "invalid"}, 422),
        ({k: v for k, v in ios.items() if k != "X-Session-Id"}, 400),
        ([*ios.items(), ("X-Session-Id", ios["X-Session-Id"])], 401),
    ]
    reference = []
    for i, (user, status) in enumerate(cases):
        response = await api.get(SNAPSHOT, headers=user)
        require(
            response.status_code == status,
            f"HTTP case {i}: expected {status}, got {response.status_code}",
        )
        body = items(response) if status == 200 else response.json()
        require(
            body == {} if status == 200 else set(body) == {"code"},
            f"HTTP case {i} fields",
        )
        reference.append((status, response_headers(response), body))
        if i == 1:
            delta = session_metrics.delta(before, await session_metrics.counters(stack))
            require(
                (delta["resolve"], delta["identity_resolve"])
                == ((2, 0) if owner == "session" else (0, 2)),
                "Wrong session owner",
            )
    require(await db.fetch(query, ids) == old, "Passive request changed activity")
    for pos, column in enumerate(("revoked_at", "access_expires_at")):
        user = headers[40 + index * 4 + pos * 2]
        await snapshot(api, user)
        await db.execute(
            f"UPDATE sessions SET {column}=now() WHERE id=$1",
            UUID(user["X-Session-Id"]),
        )
        response = await api.get(SNAPSHOT, headers=user)
        require(
            response.status_code == 401 and response.json() == {"code": "invalid_session"},
            column,
        )
    return reference


def registration(account, sid, age=0):
    return {
        "account_id": str(account),
        "connection_id": sid,
        "confirmed_at": (datetime.now(UTC) - timedelta(seconds=age)).isoformat(),
    }


async def call(client, method, data, status=200, headers=None):
    r = await client.post(RPC + method, json=data, headers=headers)
    require(r.status_code == status, f"RPC {method}: expected {status}, got {r.status_code}")
    if status == 204:
        require(not r.content, "Nonempty 204")
        return
    body = r.json()
    if status >= 400:
        code = {403: "forbidden", 422: "invalid_request"}[status]
        require(body == {"code": code}, f"Unexpected {method} denial")
    return body


async def internal(stack, client, account):
    sid, missing = str(uuid4()), str(uuid4())
    good = registration(account, sid)
    close = {"connection_id": sid, "lost": False}
    token = "X-Internal-Token"
    key = stack.env["SIMPLECHAT_HEARTBEAT_RPC_KEY"]
    wrong = stack.env["SIMPLECHAT_INTERNAL_TOKEN"]
    methods = [("connect", good), ("disconnect", close), ("renew", {"ids": [sid]})]
    for method, data in methods:
        request = client.build_request("POST", RPC + method, json=data)
        del request.headers[token]
        require((await client.send(request)).status_code == 403, f"Unauthenticated {method}")
        await call(client, method, data, 403, {token: wrong})
        await call(client, method, data, 403, [(token, key), (token, key)])
        await call(client, method, {}, 422)
        await call(client, method, data | {"extra": True}, 422)
    for method, data in [
        ("connect", good | {"confirmed_at": "2026-01-01T10:00:00"}),
        ("connect", good | {"connection_id": "bad-id"}),
        ("renew", {"ids": []}),
        ("renew", {"ids": [sid] * 501}),
        ("renew", {"ids": [sid, "bad-id"]}),
        ("disconnect", close | {"lost": 1}),
        ("disconnect", close | {"lost": "false"}),
    ]:
        await call(client, method, data, 422)
    for age in (31, -8):
        require(
            await call(client, "connect", registration(account, sid, age)) is False,
            "Time range",
        )
    db = stack.databases["realtime"]
    future = registration(account, sid, -4)
    require(await call(client, "connect", future) is True, "Valid clock skew rejected")
    visit = await db.fetchval(VISIT, account)
    require(visit < timestamp(future["confirmed_at"]), "Future visit not capped")
    require(
        await call(client, "connect", registration(account, sid, 10)) is True,
        "Old duplicate",
    )
    require(await db.fetchval(VISIT, account) == visit, "Last visit moved backwards")
    require(
        await call(client, "connect", registration(uuid4(), sid)) is False,
        "Changed socket owner",
    )
    second = str(uuid4())
    require(await call(client, "connect", registration(account, second)) is True, "Second socket")
    require(await redis(stack, "SCRIPT", "FLUSH") == "OK", "Failed to drop cached Lua")
    renewed = await call(client, "renew", {"ids": [sid, missing] * 249 + [sid, second]})
    require(
        len(renewed) == 2 and set(renewed) == {sid, second},
        "Unexpected renewal set after script eviction",
    )
    await call(client, "disconnect", {"connection_id": second, "lost": True}, 204)
    visit = await db.fetchval(VISIT, account)
    await call(client, "disconnect", close | {"lost": True}, 204)
    await call(client, "disconnect", close, 204)
    require(await db.fetchval(VISIT, account) == visit, "A lost socket advanced the visit")
    require(
        await call(client, "renew", {"ids": [sid]}) == [],
        "Renew revived a closed socket",
    )
    require(
        await call(client, "connect", registration(account, sid)) is False,
        "Late connect",
    )


class Events:
    """Track only presence hints and the latest notification for the tested chat."""

    def __init__(self):
        self.hints = 0
        self.sequence = 0
        self.changed = asyncio.Event()

    async def transition(self, count):
        async with asyncio.timeout(8):
            while self.hints < count:
                self.changed.clear()
                await self.changed.wait()
        require(self.hints == count, "Extra status transitions")


class Pair:
    """One of the initially empty direct chats. Use real tickets, pings and Caddy."""

    def __init__(self, data, api, tls, endpoint, chat):
        headers, rooms, users, members = data
        left, right = users[chat]
        self.left = headers[left]
        self.right = headers[right]
        self.sender = self.left | {"X-Membership-Id": str(members[chat, left])}
        self.room = rooms[chat]
        self.path = "/v1/chats/" + self.room
        self.api = api
        self.tls = tls
        self.url = "wss://" + endpoint + "/v1/events"

    async def send(self):
        message = {
            "client_message_id": str(uuid4()),
            "kind": "text",
            "text": "synthetic",
        }
        r = await self.api.post(self.path + "/messages", headers=self.sender, json=message)
        require(r.status_code == 201, f"Send returned {r.status_code}")
        return int(r.json()["created_seq"])

    @asynccontextmanager
    async def socket(self, user, presence=True):
        ticket = (await self.api.post("/v1/sessions/ws-tickets", headers=user)).raise_for_status()
        async with websockets.connect(
            self.url + ("?presence=1" if presence else ""),
            ssl=self.tls,
            proxy=None,
            additional_headers={"X-SimpleChat-Client": "ios"},
        ) as ws:
            await ws.send(json.dumps({"ticket": ticket.json()["ticket"]}))
            ready = json.loads(await asyncio.wait_for(ws.recv(), 12))
            require(
                ready["type"] == "ready" and ready.get("presence", False) is presence,
                "WSS ready",
            )
            yield ws

    @asynccontextmanager
    async def live(self, user, presence=True):
        async with self.socket(user, presence) as ws:
            events = Events()

            async def listen():
                async for raw in ws:
                    event = json.loads(raw)
                    if event["type"] == "ping":
                        require(presence, "Legacy ping")
                        await ws.send('{"v":1,"type":"pong"}')
                    if event["type"] == "presence.changed":
                        require(
                            presence and event == HINT,
                            "Unexpected or identifying WSS hint",
                        )
                        events.hints += 1
                    if event["type"] == "chat.changed" and event["chat_id"] == self.room:
                        events.sequence = max(events.sequence, int(event["last_event_seq"]))
                    events.changed.set()

            async with asyncio.TaskGroup() as group:
                task = group.create_task(listen())
                try:
                    yield events
                    require(not task.done(), "Unexpected WSS disconnect")
                finally:
                    task.cancel()

    async def delivery(self, events):
        sequence = await self.send()
        async with asyncio.timeout(12):
            while events.sequence < sequence:
                events.changed.clear()
                await events.changed.wait()


async def account_for(stack, user):
    return await stack.databases["identity"].fetchval(
        "SELECT account_id FROM sessions WHERE id=$1", UUID(user["X-Session-Id"])
    )


async def visibility(stack, pair, outsider, group_member, device):
    api = pair.api
    subject = await account_for(stack, pair.left)
    # A second device for this account, with an independent session and access token.
    await stack.databases["identity"].execute(
        "UPDATE sessions SET account_id=$1 WHERE id=$2",
        subject,
        UUID(device["X-Session-Id"]),
    )
    online = {pair.room: None}
    async with (
        pair.live(pair.right) as peer,
        pair.live(outsider) as other,
        pair.live(pair.right, False),
    ):
        require(not await snapshot(api, group_member), "Shared group exposed the online outsider")
        require(not await snapshot(api, pair.left), "Empty chat granted access")
        async with pair.live(pair.left):
            require(not await snapshot(api, pair.right), "Empty chat exposed a visit")
            await pair.send()
            require(await snapshot(api, pair.right) == online, "Missing first message")
            r = await api.get(SNAPSHOT, params={"account_id": str(subject)}, headers=outsider)
            require(not items(r), "Account ID bypassed visibility")
            for name in ("archived", "hidden"):
                for value in (True, False):
                    r = await api.patch(
                        pair.path + "/preferences",
                        headers=pair.sender,
                        json={name: value},
                    )
                    require(r.status_code == 204, "Chat preference")
                    require(
                        await snapshot(api, pair.left) == online,
                        "Preferences affected visibility",
                    )
        await peer.transition(1)
        require((await snapshot(api, pair.right))[pair.room] is not None, "No offline visit")
        async with pair.live(pair.left):
            await peer.transition(2)
            async with pair.live(pair.left), pair.live(device):
                require(await snapshot(api, pair.right) == online, "Multiple devices")
            require(
                await snapshot(api, pair.right) == online,
                "Closing one device changed status",
            )
            block = "/v1/blocks/" + str(subject)
            (await api.put(block, headers=pair.right)).raise_for_status()
            for user in (pair.left, pair.right):
                require(not await snapshot(api, user), "Blocked status visible")

        # A WebSocket close handshake can finish before the worker's disconnect RPC.
        async def offline():
            return not await redis(stack, "ZSCORE", PREFIX + "index", str(subject))

        await until(offline)
        # Confirm delivery of a later WSS event before checking the absence of a hint.
        (await api.delete(block, headers=pair.right)).raise_for_status()
        await pair.delivery(peer)
        require(peer.hints == 2 and not other.hints, "Blocked or unrelated hint")
        require((await snapshot(api, pair.right))[pair.room] is not None, "After unblock")


async def outage(stack, pair):
    db = stack.databases["realtime"]
    subject = await account_for(stack, pair.right)
    await pair.send()
    async with pair.socket(pair.right) as ws:

        async def receive(kind):
            async with asyncio.timeout(15):
                while True:
                    event = json.loads(await ws.recv())
                    if event["type"] == kind:
                        return event
                    require(event["type"] != "ping", "Missed a live ping")

        async with stopped(stack, "presence"):
            r = await pair.api.get(SNAPSHOT, headers=pair.left)
            require(r.status_code == 503, "Presence stopped")
            await receive("ping")
            await ws.send('{"v":1,"type":"pong"}')
            sequence = await pair.send()
            while int((await receive("chat.changed"))["last_event_seq"]) < sequence:
                # The initial seed write can still have been in flight at ready.
                pass
            before = await db.fetchval(VISIT, subject)
        await receive("ping")
        require(
            before == await db.fetchval(VISIT, subject),
            "Visit advanced without a new pong",
        )
        await ws.send('{"v":1,"type":"pong"}')
        await until(
            lambda: db.fetchval(
                "SELECT last_seen_at>$2 FROM account_presence WHERE account_id=$1",
                subject,
                before,
            )
        )
        require(
            await snapshot(pair.api, pair.left) == {pair.room: None},
            "No recovery after pong",
        )


async def rejected_frames(pair, user):
    async with pair.socket(user) as ws:
        await ws.send('{"v":1,"type":"pong"}')
        await asyncio.wait_for(ws.wait_closed(), 8)
        require(ws.close_code == 1008, "Unexpected pong accepted")
    async with pair.socket(user) as ws:
        ping = json.loads(await asyncio.wait_for(ws.recv(), 15))
        require(ping == {"v": 1, "type": "ping"}, "Unexpected heartbeat")
        await asyncio.wait_for(ws.wait_closed(), 15)
        require(ws.close_code == 1013, "Missing pong not detected")


async def switch_owner(stack, owner):
    stack.env["SIMPLECHAT_PRESENCE_SESSION_OWNER"] = owner
    await stack.compose("stop", "presence")
    await recreate_peer(stack, "presence")
    await stack.verify_presence()


@asynccontextmanager
async def rpc_client(stack):
    port = await stack.port("presence", 8000)
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{port}",
        headers={"X-Internal-Token": stack.env["SIMPLECHAT_HEARTBEAT_RPC_KEY"]},
        trust_env=False,
    ) as client:
        yield client


async def gateway(stack):
    port = await stack.port("api", 8000)
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as api:
        contract = (await api.get("/openapi.json")).raise_for_status().content
        require(
            contract == (BACKEND.parent / "contracts" / "openapi.json").read_bytes(),
            "OpenAPI mismatch",
        )
        for method in ("connect", "renew", "disconnect"):
            response = await api.post(RPC + method, json={})
            require(response.status_code == 404, "Gateway exposed an internal method")


async def redis(stack, *args):
    return await stack.compose("exec", "-T", "redis", "redis-cli", "--raw", *args)


async def revoke(stack, pair):
    subject = await account_for(stack, pair.right)
    await pair.send()
    async with pair.live(pair.left) as events:
        async with pair.socket(pair.right) as ws:
            await events.transition(1)
            revoked = await pair.api.delete(
                "/v1/sessions/" + pair.right["X-Session-Id"], headers=pair.right
            )
            revoked.raise_for_status()
            await asyncio.wait_for(ws.wait_closed(), 8)
            require(ws.close_code == 1008, "Revoked socket remained active")
        await events.transition(2)
        visit = await stack.databases["realtime"].fetchval(VISIT, subject)
        require(
            visit and await snapshot(pair.api, pair.left) == {pair.room: visit},
            "Revocation lost the last visit",
        )


async def crash(stack, pair):
    # Simulate the death of the WSS worker. No disconnect RPC can run.
    subject = await account_for(stack, pair.right)
    await pair.send()
    async with pair.socket(pair.right) as ws:
        prior = await stack.databases["realtime"].fetchval(VISIT, subject)
        require(
            prior and await snapshot(pair.api, pair.left) == {pair.room: None},
            "No initial live visit",
        )
        await stack.compose("kill", "-s", "SIGKILL", "realtime")
        try:
            await asyncio.wait_for(ws.wait_closed(), 10)
            key = PREFIX + "account:" + str(subject)
            sid = await redis(stack, "ZRANGE", key, "0", "0")
            require(
                sid and await redis(stack, "GET", PREFIX + "socket:" + sid) == str(subject),
                "Unexpected disconnect",
            )

            # Use server time for the lease boundary. The 5 s cleanup poll
            # must not extend online status past the original 30 s.
            async def at_offset(seconds):
                now = await stack.databases["realtime"].fetchval("SELECT clock_timestamp()")
                await asyncio.sleep(max(0, seconds - (now - prior).total_seconds()))

            await at_offset(27)
            require(await snapshot(pair.api, pair.left) == {pair.room: None}, "Lease expired early")
            await at_offset(30.2)
            require(
                await snapshot(pair.api, pair.left) == {pair.room: prior},
                "Stale online after crash",
            )
            async with rpc_client(stack) as client:
                require(await call(client, "renew", {"ids": [sid]}) == [], "Late renew")
                await call(client, "disconnect", {"connection_id": sid, "lost": False}, 204)
            require(
                await snapshot(pair.api, pair.left) == {pair.room: prior},
                "Crash changed last visit",
            )

            async def swept():
                return not await redis(stack, "ZSCORE", PREFIX + "index", str(subject))

            async with asyncio.timeout(12):
                await until(swept)
        finally:
            await stack.compose("start", "--wait", "realtime")
    async with pair.live(pair.right):
        require(
            await snapshot(pair.api, pair.left) == {pair.room: None},
            "WSS recovery after crash",
        )


async def handoff(stack, pair):
    await pair.send()
    db = stack.databases["realtime"]
    subject = await account_for(stack, pair.right)
    async with pair.live(pair.left) as watcher:
        async with pair.live(pair.right) as peer:
            await watcher.transition(1)
            original = await stack.compose("ps", "-q", "realtime")
            for owner in ("identity", "session"):
                sid = str(uuid4())
                async with rpc_client(stack) as client:
                    await call(client, "disconnect", {"connection_id": sid, "lost": False}, 204)
                await switch_owner(stack, owner)
                require(
                    original == await stack.compose("ps", "-q", "realtime"),
                    "WSS worker replaced",
                )
                require(
                    await snapshot(pair.api, pair.left) == {pair.room: None},
                    "Live status lost on switch",
                )
                async with rpc_client(stack) as client:
                    require(
                        await call(client, "connect", registration(subject, sid)) is False,
                        "Closed ID resurrected",
                    )
                after = await db.fetchval("SELECT clock_timestamp()")
                async with asyncio.timeout(25):
                    await until(
                        lambda after=after: db.fetchval(
                            "SELECT last_seen_at>$2 FROM account_presence WHERE account_id=$1",
                            subject,
                            after,
                        )
                    )
                await pair.delivery(peer)
                require(
                    watcher.hints == 1 and not peer.hints,
                    "Extra status transition",
                )
        await watcher.transition(2)
        visit = await db.fetchval(VISIT, subject)
        require(
            visit > after and await snapshot(pair.api, pair.left) == {pair.room: visit},
            "Visit changed during session owner switch",
        )


async def dependency_failures(stack, pair):
    # Run last. Stopping PostgreSQL invalidates the fixture's SQL observers.
    expected = await snapshot(pair.api, pair.left)
    require(expected.get(pair.room), "Need a known offline visit")
    errors = {}
    for service in ("chat", "redis", "session", "db"):
        async with stopped(stack, service):
            r = await pair.api.get(SNAPSHOT, headers=pair.left)
            require(
                r.status_code == 503 and set(r.json()) == {"code"},
                f"Wrong error during {service} outage ({r.status_code})",
            )
            errors[service] = r.json()["code"]
            if service in ("redis", "db"):
                async with rpc_client(stack) as client:
                    require(
                        (await client.get("/health")).status_code >= 500,
                        f"Healthy with {service} down",
                    )

        async def restored():
            r = await pair.api.get(SNAPSHOT, headers=pair.left)
            return r.status_code == 200 and items(r) == expected

        await until(restored)
    return errors


async def check():
    with patch.dict(
        os.environ,
        LOAD_SESSION="go",
        LOAD_CHAT_READ="both",
        LOAD_PROFILE_OWNER="profile",
        LOAD_PRESENCE_SESSION_OWNER="session",
    ):
        async with (
            environment(None, inbox_mode="v1") as (_, data, tls, endpoint, stack),
            httpx.AsyncClient(
                base_url="https://" + endpoint,
                verify=tls,
                timeout=15,
                trust_env=False,
                headers={"Accept-Encoding": "identity"},
            ) as api,
        ):
            await guard(stack)
            stack.command += ["-f", str(HERE / "presence-compat.yaml")]
            headers = data[0]
            await session_metrics.activity_fixture(stack, api, headers)
            reference = None
            routes = []
            for index, owner in enumerate(("identity", "session")):
                print(owner, "HTTP and private RPC", flush=True)
                await switch_owner(stack, owner)
                await gateway(stack)
                sample = await public(stack, api, headers, owner, index)
                if reference is None:
                    reference = sample
                require(sample == reference, "Public response mismatch")
                async with rpc_client(stack) as client:
                    await internal(stack, client, await account_for(stack, headers[90 + index]))
                print(owner, "WSS visibility", flush=True)
                await visibility(
                    stack,
                    Pair(data, api, tls, endpoint, 2 + 2 * index),
                    headers[10],
                    headers[0],
                    headers[22 + 4 * index],
                )
                routes.append(owner)
                if owner == "session":
                    pair = Pair(data, api, tls, endpoint, 12 + index * 2)
                    print("outage and ping checks", flush=True)
                    async with asyncio.TaskGroup() as jobs:
                        jobs.create_task(outage(stack, pair))
                        jobs.create_task(rejected_frames(pair, headers[74]))
                    print("session revocation and WSS worker crash", flush=True)
                    await revoke(stack, Pair(data, api, tls, endpoint, 20 + 2 * index))
                    await crash(stack, Pair(data, api, tls, endpoint, 28 + 2 * index))
            print("Session -> Identity -> Session with live sockets", flush=True)
            await handoff(stack, Pair(data, api, tls, endpoint, 38))
            print("Go Presence dependency failures", flush=True)
            errors = await dependency_failures(stack, Pair(data, api, tls, endpoint, 2))
            require(
                errors
                == {
                    "chat": "service_unavailable",
                    "redis": "presence_unavailable",
                    "session": "service_unavailable",
                    "db": "service_unavailable",
                },
                f"Outage response mismatch {errors}",
            )
            return {
                "routes": routes,
                "http_cases": len(reference),
                "rpc": True,
                "wss": True,
                "session_owner_handoff": True,
                "outages": errors,
            }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = json.dumps(asyncio.run(check()), indent=2)
    if args.output:
        args.output.write_text(report + "\n")
    print(report)
