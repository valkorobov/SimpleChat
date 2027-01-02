"""Exercise a disposable Compose stack, leaving two accounts and a direct chat.

Run from the backend directory with
docker compose exec -T identity python - < ../ops/check-services.py
Add --media after the dash once ClamAV has downloaded its signatures.
Go Chat Write is always checked. Add --chat-read [both|public|snapshot|off]
to exercise read routing, --session go for Go Session. With --traces verify the actual HTTP owners.
"""

import argparse
import asyncio
import json
import secrets
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import websockets

API = "http://api:8000/v1/"
CLIENT = {"X-SimpleChat-Client": "ios"}
type Headers = dict[str, str]


def demo_invites() -> list[str]:
    result = subprocess.check_output(
        [sys.executable, "-m", "simplechat.cli", "demo-invites"], timeout=30
    )
    return list(json.loads(result)["codes"])


async def register(api: httpx.AsyncClient, code: str) -> tuple[Headers, str]:
    username = "smoke_" + secrets.token_hex(6)
    body = {
        "code": code,
        "login": "private_" + username,
        "password": secrets.token_urlsafe(24),
        "username": username,
        "display_name": username.title(),
    }
    session = (await api.post("registrations", json=body)).raise_for_status().json()
    headers = {
        "Authorization": "Bearer " + session["access_token"],
        "X-Session-Id": session["session_id"],
    }
    return headers, session["profile"]["account_id"]


async def check_trace(trace_id: str, forbidden: list[str], *, reader_enabled: bool) -> None:
    """Check all three signals through the same Grafana read path used by a developer."""
    async with (
        httpx.AsyncClient(
            base_url="http://grafana:3000/api/datasources/proxy/uid/", trust_env=False
        ) as grafana,
        asyncio.timeout(90),
    ):
        plugin = await grafana.get(
            "http://grafana:3000/api/plugins/grafana-exploretraces-app/settings"
        )
        if not plugin.raise_for_status().json()["enabled"]:
            raise RuntimeError("Traces Drilldown is disabled")
        while True:
            await asyncio.sleep(2)
            trace = await grafana.get(
                f"tempo/api/traces/{trace_id}", headers={"Accept": "application/json"}
            )
            if trace.status_code == 404:
                continue
            spans = [
                span
                for batch in trace.raise_for_status().json()["batches"]
                for scope in batch["scopeSpans"]
                for span in scope["spans"]
            ]
            expected = {
                "POST /internal/resolve",
                "kafka.publish",
                "kafka.process",
                "redis.publish",
                "redis.receive",
                "websocket.send",
            }
            if not expected.issubset({s["name"] for s in spans}):
                continue
            if not any(s.get("links") and s["name"] == "kafka.process" for s in spans):
                raise RuntimeError("Missing Kafka span link")
            logs = await grafana.get(
                "loki/loki/api/v1/query_range",
                params={"query": f'{{service_name="chat-write"}} | trace_id="{trace_id}"'},
            )
            metrics = await grafana.get(
                "prometheus/api/v1/query",
                params={"query": "max by (job) (simplechat_service_up) == 1"},
            )
            now = int(time.time())
            rates = await grafana.get(
                "tempo/api/metrics/query_range",
                params={
                    "q": '{resource.service.name="chat-write"} | rate()',
                    "start": now - 180,
                    "end": now,
                    "step": "10s",
                },
            )
            for response in (trace, logs, metrics, rates):
                content = json.dumps(response.raise_for_status().json(), ensure_ascii=False)
                if any(value in content for value in forbidden):
                    raise RuntimeError("Sensitive data in telemetry")
            if not logs.json()["data"]["result"] or not rates.json().get("series"):
                continue
            count = metrics.json()["data"]["result"]
            expected = {
                "identity",
                "chat",
                "chat-write",
                "realtime",
                "session",
                "calls",
                "media",
                "notifications",
                "file-delivery",
                "presence",
                "inbox",
                "profile",
            }
            if reader_enabled:
                expected.add("chat-read")
            if expected <= {row["metric"]["job"].removeprefix("simplechat/") for row in count}:
                print(
                    f"Grafana trace, TraceQL metrics, Loki correlation and {len(expected)} services passed"
                )
                return


@asynccontextmanager
async def check_write_routing(api: httpx.AsyncClient) -> AsyncIterator[None]:
    """Count the send and retry, edit and conflict, reaction pair, and deletion."""
    counters = "http://chat-write:8000/internal/admission"
    before = (await api.get(counters)).raise_for_status().json()
    yield
    after = (await api.get(counters)).raise_for_status().json()
    if (
        after["instance"] != before["instance"]
        or after["admitted"] - before["admitted"] != 2
        or after["actions"] - before["actions"] != 5
    ):
        raise RuntimeError("Unexpected Chat Write routing or concurrent changes")
    print("Go Chat Write handled send, retry and all five action requests")


async def check_presence(
    api: httpx.AsyncClient, sender: Headers, chat_id: str, *, online: bool
) -> None:
    # Realtime can send ready before registration finishes, and the WebSocket
    # close handshake can finish before the disconnect reaches Presence.
    async with asyncio.timeout(5):
        while True:
            page = (await api.get("presence", headers=sender)).raise_for_status().json()
            if items := page["items"]:
                [peer] = items
                if peer["chat_id"] != chat_id:
                    raise RuntimeError("Unexpected peer in presence snapshot")
                if peer["online"] is online:
                    if (peer["last_seen_at"] is None) != online:
                        raise RuntimeError("Inconsistent last visit in presence snapshot")
                    return
            await asyncio.sleep(0.1)


async def check_messages(
    api: httpx.AsyncClient,
    sender: Headers,
    reader: Headers,
    chat_id: str,
    traces: bool,
    chat_read: str | None,
    session: str = "split",
    chat_access: str = "chat",
) -> None:
    path = f"chats/{chat_id}"
    ticket = (await api.post("sessions/ws-tickets", headers=reader)).raise_for_status().json()
    async with (
        asyncio.timeout(60),
        websockets.connect(
            "ws://api:8000/v1/events?presence=1", additional_headers=CLIENT, proxy=None
        ) as ws,
    ):
        await ws.send(json.dumps({"ticket": ticket["ticket"]}))
        ready = json.loads(await ws.recv())
        if ready["type"] != "ready" or ready.get("presence") is not True:
            raise RuntimeError("Realtime did not acknowledge a presence-enabled ticket")
        body = {
            "client_message_id": str(uuid4()),
            "kind": "text",
            "text": "Привет из Compose",
        }
        response = await api.post(path + "/messages", headers=sender, json=body)
        message = response.raise_for_status().json()
        if trace_id := response.headers.get("x-trace-id"):
            print("Message trace_id", trace_id)
        retry = await api.post(path + "/messages", headers=sender, json=body)
        if response.status_code != 201 or retry.status_code != 200 or retry.json() != message:
            raise RuntimeError("Message retry was not idempotent")
        while True:
            hint = json.loads(await ws.recv())
            if hint["type"] == "ping":
                await ws.send('{"v":1,"type":"pong"}')
            if hint["type"] == "chat.changed" and hint["chat_id"] == chat_id:
                if hint["last_event_seq"] != message["created_seq"]:
                    raise RuntimeError("Unexpected realtime cursor")
                break
        await check_presence(api, sender, chat_id, online=True)
    await check_presence(api, sender, chat_id, online=False)
    print("Presence registration and last visit after disconnect passed")

    if traces:
        if not trace_id:
            raise RuntimeError("Enable observability with 100% trace sampling")
        await check_trace(
            trace_id,
            [
                body["text"],
                chat_id,
                ticket["ticket"],
                sender["Authorization"].split()[1],
                sender["X-Session-Id"],
            ],
            reader_enabled=chat_read not in (None, "off") or chat_access == "chat-read",
        )

    events = (await api.get(path + "/events?after=0", headers=reader)).raise_for_status()
    delta = events.json()
    [copy] = delta["messages"]
    if copy["message_id"] != message["message_id"] or copy["text"] != body["text"]:
        raise RuntimeError("Realtime hint did not lead to the sent message")
    listing = (await api.get("chats", headers=reader)).raise_for_status()
    [chat] = listing.json()["items"]
    if chat["unread_count"] != 1:
        raise RuntimeError("Missing unread message")
    if chat_read is not None:
        message_id = copy["message_id"]
        history = (await api.get(path + "/messages", headers=reader)).raise_for_status()
        context = (
            await api.get(f"{path}/messages/{message_id}/context", headers=reader)
        ).raise_for_status()
        origins = (
            await api.post(
                path + "/forward-origins",
                headers=reader | {"X-Membership-Id": chat["membership_id"]},
                json={"message_ids": [message_id]},
            )
        ).raise_for_status()
        if origins.json() != [] or any(
            page.json()["items"] != [copy] or page.json()["membership_id"] != chat["membership_id"]
            for page in (history, context)
        ):
            raise RuntimeError("Chat reads disagree after the message commit")
        if traces:
            await check_read_traces(
                chat_read,
                listing,
                {
                    "GET /v1/chats/{chat_id}/events": events,
                    "GET /v1/chats/{chat_id}/messages": history,
                    "GET /v1/chats/{chat_id}/messages/{message_id}/context": context,
                    "POST /v1/chats/{chat_id}/forward-origins": origins,
                },
                [
                    body["text"],
                    message_id,
                    chat_id,
                    reader["X-Session-Id"],
                    reader["Authorization"].split()[1],
                ],
                session,
            )
    read = {
        "membership_id": chat["membership_id"],
        "last_read_seq": copy["created_seq"],
    }
    state = (await api.put(path + "/read", headers=reader, json=read)).raise_for_status().json()
    [peer] = (await api.get("chats", headers=sender)).raise_for_status().json()["items"]
    expected = [{"after_seq": "0", "through_seq": copy["created_seq"]}]
    if state["unread_count"] or peer["read_receipts"] != expected:
        raise RuntimeError("Read acknowledgement was not recorded")
    print("Registration, direct chat, send/retry, WebSocket, delta and read receipt passed")
    await check_actions(api, sender, response, traces, session)


async def check_actions(
    api: httpx.AsyncClient,
    sender: Headers,
    created: httpx.Response,
    traces: bool,
    session: str = "split",
) -> None:
    message = created.json()
    path = "messages/" + message["message_id"]
    body = {"expected_version": message["content_version"], "text": "Исправлено из Compose"}
    edit = (await api.patch(path, headers=sender, json=body)).raise_for_status()
    conflict = await api.patch(path, headers=sender, json=body)
    if (
        edit.json()["text"] != body["text"]
        or conflict.status_code != 409
        or conflict.json()
        != {
            "code": "version_conflict",
            "current": edit.json(),
        }
    ):
        raise RuntimeError("Edit conflict did not return the latest message")
    reaction = path + "/reactions/like"
    put = (await api.put(reaction, headers=sender)).raise_for_status()
    remove = (await api.delete(reaction, headers=sender)).raise_for_status()
    if (
        put.json()["reactions"] != [{"emoji_id": "like", "count": 1, "mine": True}]
        or remove.json()["reactions"]
    ):
        raise RuntimeError("Reaction changes were lost")
    delete = (await api.delete(path, headers=sender)).raise_for_status()
    if not delete.json().get("deleted_at") or delete.json()["text"]:
        raise RuntimeError("Missing deletion marker")
    if traces:
        forbidden = [
            message["chat_id"],
            message["message_id"],
            message["text"],
            body["text"],
            sender["Authorization"].split()[1],
            sender["X-Session-Id"],
        ]
        async with asyncio.TaskGroup() as jobs:
            for response, route in (
                (created, "POST /v1/chats/{chat_id}/messages"),
                (edit, "PATCH /v1/messages/{message_id}"),
                (delete, "DELETE /v1/messages/{message_id}"),
                (put, "PUT /v1/messages/{message_id}/reactions/{emoji_id}"),
                (remove, "DELETE /v1/messages/{message_id}/reactions/{emoji_id}"),
            ):
                expected = {
                    ("chat-write", route),
                    ("session" if session == "go" else "identity", "POST /internal/resolve"),
                }
                jobs.create_task(check_route_trace(response, forbidden, expected))
    print("Edit, conflict, reactions and deletion passed")


async def check_read_traces(
    mode: str,
    listing: httpx.Response,
    reads: dict[str, httpx.Response],
    forbidden: list[str],
    session: str = "split",
) -> None:
    owner = "chat-read" if mode in ("both", "public") else "chat"
    snapshot = "chat-read" if mode in ("both", "snapshot") else "chat"
    async with asyncio.TaskGroup() as jobs:
        for route, response in reads.items():
            public = {
                (owner, route),
                ("session" if session == "go" else "identity", "POST /internal/resolve"),
            }
            jobs.create_task(check_route_trace(response, forbidden, public))
        private = {("inbox", "GET /v1/chats"), (snapshot, "POST /internal/inbox/snapshot")}
        if session != "split":
            private.add(
                ("session" if session == "go" else "identity", "POST /internal/resolve-inbox")
            )
        jobs.create_task(check_route_trace(listing, forbidden, private))
    print(f"Public reads reached {owner} and Inbox snapshots reached {snapshot}")


async def check_route_trace(
    response: httpx.Response, forbidden: list[str], expected: set[tuple[str, str]]
) -> None:
    trace_id = response.headers.get("x-trace-id")
    if not trace_id:
        raise RuntimeError(f"Missing trace ID for {expected}")
    async with httpx.AsyncClient(trust_env=False) as grafana, asyncio.timeout(60):
        while True:
            await asyncio.sleep(2)
            trace = await grafana.get(
                f"http://grafana:3000/api/datasources/proxy/uid/tempo/api/traces/{trace_id}",
                headers={"Accept": "application/json"},
            )
            if trace.status_code == 404:
                continue
            trace.raise_for_status()
            if any(value in trace.text for value in forbidden):
                raise RuntimeError("Sensitive data in HTTP trace")
            observed = {
                (attr["value"]["stringValue"], span["name"])
                for batch in trace.json()["batches"]
                for attr in batch["resource"]["attributes"]
                if attr["key"] == "service.name"
                for scope in batch["scopeSpans"]
                for span in scope["spans"]
            }
            for service, name in tuple(observed):
                if name == "POST /internal/inbox/snapshot-v2":
                    observed.add((service, "POST /internal/inbox/snapshot"))
            if expected <= observed:
                return


async def check_media(
    api: httpx.AsyncClient,
    sender: Headers,
    reader: Headers,
    chat_id: str,
    traces: bool,
    session: str = "split",
) -> None:
    data = b"SimpleChat media smoke test " + uuid4().hex.encode()
    request = {
        "chat_id": chat_id,
        "size": len(data),
        "name": "check.txt",
        "mime": "text/plain",
        "kind": "file",
    }
    grant = (await api.post("uploads", headers=sender, json=request)).raise_for_status().json()
    # Route to the local MinIO container while retaining the signed public Host.
    signed = httpx.URL(grant["put_url"])
    url = signed.copy_with(scheme="http", host="minio", port=9000)
    headers = grant["headers"] | {"Host": signed.netloc.decode("ascii")}
    async with httpx.AsyncClient(trust_env=False) as direct:
        put = await direct.put(url, headers=headers, content=data)
        if not put.is_success:
            raise RuntimeError(f"MinIO rejected the signed upload (HTTP {put.status_code})")
    path = "uploads/" + grant["upload_id"]
    result = (await api.post(path + "/complete", headers=sender)).raise_for_status().json()
    async with asyncio.timeout(120):
        while result["status"] == "processing":
            await asyncio.sleep(1)
            result = (await api.get(path, headers=sender)).raise_for_status().json()
    if result["status"] != "ready":
        raise RuntimeError("Media processing returned " + result["status"])
    body = {
        "kind": "file",
        "client_message_id": str(uuid4()),
        "asset_id": grant["asset_id"],
    }
    response = await api.post(f"chats/{chat_id}/messages", headers=sender, json=body)
    message = response.raise_for_status().json()
    file = await api.get(f"messages/{message['message_id']}/attachment", headers=reader)
    if file.raise_for_status().content != data:
        raise RuntimeError("Attachment differs from uploaded file")
    if traces:
        await check_route_trace(
            file,
            [
                reader["Authorization"].split()[1],
                reader["X-Session-Id"],
                message["message_id"],
                grant["asset_id"],
                chat_id,
                request["name"],
            ],
            {
                ("file-delivery", "GET /v1/messages/{message_id}/attachment"),
                ("session" if session == "go" else "identity", "POST /internal/resolve"),
                ("chat", "POST /internal/files/resolve"),
            },
        )
        print("File Delivery, session validation and Chat share one download trace")
    print("Signed upload, media processing and attachment download passed")


@asynccontextmanager
async def call_events(
    api: httpx.AsyncClient, reader: Headers
) -> AsyncIterator[websockets.ClientConnection]:
    # Realtime can start before Calls. Only retry discovery, never a call command.
    for attempt in range(6):
        if attempt:
            await asyncio.sleep(2)
        ticket = (await api.post("sessions/ws-tickets", headers=reader)).raise_for_status().json()
        async with websockets.connect(
            "ws://api:8000/v1/events?calls=1", additional_headers=CLIENT, proxy=None
        ) as events:
            await events.send(json.dumps({"ticket": ticket["ticket"]}))
            ready = json.loads(await events.recv())
            if ready.get("type") != "ready":
                raise RuntimeError("Missing Realtime ready frame")
            if ready.get("calls") is True:
                yield events
                return
    raise RuntimeError("Calls unavailable for the synthetic users after discovery")


async def check_calls(
    api: httpx.AsyncClient, sender: Headers, reader: Headers, chat_id: str
) -> None:
    """Run on a disposable pilot with synthetic users, without a media device."""
    async with asyncio.timeout(30), call_events(api, reader) as events:
        endpoint = str(uuid4())
        create = {
            "chat_id": chat_id,
            "membership_id": sender["X-Membership-Id"],
            "endpoint_id": endpoint,
            "request_id": str(uuid4()),
        }
        response = await api.post("calls", json=create, headers=sender)
        call = response.raise_for_status().json()["call"]
        while json.loads(await events.recv())["type"] != "call.changed":
            pass
        snapshot = (await api.get("calls/current", headers=reader)).raise_for_status().json()
        if snapshot["call"]["call_id"] != call["call_id"]:
            raise RuntimeError("Call hint did not lead to the incoming call")
        path = "calls/" + call["call_id"]
        accept = {"endpoint_id": str(uuid4()), "request_id": str(uuid4())}
        (await api.post(path + "/accept", headers=reader, json=accept)).raise_for_status()
        ticket = await api.post(path + "/ticket", headers=sender, json={"endpoint_id": endpoint})
        async with websockets.connect(
            "ws://api:8000/v1/calls/signal", additional_headers=CLIENT, proxy=None
        ) as signal:
            await signal.send(json.dumps({"ticket": ticket.raise_for_status().json()["ticket"]}))
            if json.loads(await signal.recv())["type"] != "ready":
                raise RuntimeError("Calls rejected a valid ticket")
            end = {"endpoint_id": endpoint, "request_id": str(uuid4())}
            (await api.post(path + "/end", headers=sender, json=end)).raise_for_status()
            if json.loads(await signal.recv())["type"] != "ended":
                raise RuntimeError("Signal connection did not receive the end of the call")
    print("Calls, Realtime hint, answer, signaling ticket and hangup passed")


async def main(
    codes: list[str],
    media: bool,
    traces: bool,
    calls: bool,
    chat_read: str | None,
    session: str = "split",
    chat_access: str = "chat",
) -> None:
    async with httpx.AsyncClient(base_url=API, headers=CLIENT, timeout=15, trust_env=False) as api:
        services = {"chat", "chat-write", "presence", "realtime", "session"}
        if chat_read not in (None, "off") or chat_access == "chat-read":
            services.add("chat-read")
        for service in services:
            health = await api.get(f"http://{service}:8000/health")
            if health.raise_for_status().json().get("service") != service:
                raise RuntimeError(f"Unexpected health response from {service}")
        for path in ("admission", "stats", "diagnostics", "access-stats"):
            if (await api.get("http://api:8000/internal/" + path)).status_code != 404:
                raise RuntimeError("The gateway exposed private counters")
        stats = "http://session:8000/internal/stats"
        before = (await api.get(stats)).raise_for_status().json()
        for path in (
            "profiles",
            "profiles/export",
            "profiles/lookup",
            "profiles/snapshot",
            "resolve",
            "resolve-inbox",
            "security-preview",
            "inbox/snapshot",
            "inbox/snapshot-v2",
            "files/resolve",
            "transcription/claim",
            "transcription/audio",
            "transcription/resolve",
            "transcription/renew",
            "transcription/finish",
            "calls/live",
            "calls/peers",
            "calls/web-push-claim",
            "web-push/ring",
            "voip/ring",
            "voip/verify",
            "realtime/active",
            "realtime/consume",
            "realtime/readers",
            "realtime/typing-peer",
            "realtime/peers",
            "presence/connect",
            "presence/renew",
            "presence/disconnect",
        ):
            private = await api.post("http://api:8000/internal/" + path, json={})
            if private.status_code != 404:
                raise RuntimeError("The gateway exposed an internal endpoint")
        first, second = codes
        sender, _ = await register(api, first)
        reader, peer = await register(api, second)
        card = (await api.get("me", headers=reader)).raise_for_status().json()
        found = await api.get("profiles/by-username/" + card["username"], headers=sender)
        if card["account_id"] != peer or found.raise_for_status().json() != card:
            raise RuntimeError("Profile lookup mismatch")
        # This username also matches the wildcard for profile avatar downloads.
        conflict = await api.get("profiles/by-username/avatar", headers=reader)
        if conflict.status_code == 404:
            if conflict.json()["code"] != "profile_not_found":
                raise RuntimeError("Unexpected username lookup error")
        elif conflict.raise_for_status().json()["username"] != "avatar":
            raise RuntimeError("Wrong service handled the username lookup")
        (await api.get("presence", headers=reader)).raise_for_status()
        response = await api.post("chats/direct", headers=sender, json={"account_id": peer})
        chat = response.raise_for_status().json()
        sender["X-Membership-Id"] = chat["membership_id"]
        async with check_write_routing(api):
            await check_messages(
                api, sender, reader, chat["chat_id"], traces, chat_read, session, chat_access
            )
        if calls:
            await check_calls(api, sender, reader, chat["chat_id"])
        if media:
            await check_media(api, sender, reader, chat["chat_id"], traces, session)

        # Unbinding requires a live iOS session but never calls the APNs provider.
        (await api.delete("notifications/device", headers=reader)).raise_for_status()
        (await api.delete("sessions/" + reader["X-Session-Id"], headers=reader)).raise_for_status()
        for method, path in (
            ("GET", "me"),
            ("GET", "chats"),
            ("GET", f"chats/{chat['chat_id']}/messages"),
            ("GET", "presence"),
            ("DELETE", "notifications/device"),
        ):
            if (await api.request(method, path, headers=reader)).status_code != 401:
                raise RuntimeError(f"Revoked credentials still work on {path}")
        after = (await api.get(stats)).raise_for_status().json()
        if after["active_results"] <= before["active_results"]:
            raise RuntimeError("Missing WebSocket session validation by Go Session")
        print("Go Session verified the Realtime connection")
        if session == "go":
            if any(after[k] <= before[k] for k in ("resolve", "resolve_inbox")):
                raise RuntimeError("Missing Session traffic")
            print("Go Session handled verification and the combined Inbox request")
        print("Gateway isolation, device removal and immediate session revocation passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--media", action="store_true", help="Also test MinIO and ClamAV")
    parser.add_argument("--calls", action="store_true", help="Check an enabled call pilot")
    parser.add_argument(
        "--chat-read",
        nargs="?",
        const="both",
        choices=("off", "snapshot", "public", "both"),
        help="Exercise Chat Read and check routing against the selected mode",
    )
    parser.add_argument(
        "--traces", action="store_true", help="Verify Grafana and all three signals"
    )
    parser.add_argument("--session", choices=("split", "combined", "go"), default="split")
    parser.add_argument("--chat-access", choices=("chat", "chat-read"), default="chat")
    options = parser.parse_args()
    asyncio.run(
        main(
            demo_invites(),
            options.media,
            options.traces,
            options.calls,
            options.chat_read,
            options.session,
            options.chat_access,
        )
    )
