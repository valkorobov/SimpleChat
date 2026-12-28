"""Exercise a disposable Compose stack, leaving two accounts and a direct chat.

Run from the backend directory with
docker compose exec -T identity python - < ../ops/check-services.py
Add --media after the dash once ClamAV has downloaded its signatures.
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


async def check_trace(trace_id: str, forbidden: list[str]) -> None:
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
                params={"query": '{service_name="chat"} | trace_id="' + trace_id + '"'},
            )
            metrics = await grafana.get(
                "prometheus/api/v1/query",
                params={"query": "max by (job) (simplechat_service_up) == 1"},
            )
            now = int(time.time())
            rates = await grafana.get(
                "tempo/api/metrics/query_range",
                params={
                    "q": '{resource.service.name="chat"} | rate()',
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
                "realtime",
                "calls",
                "media",
                "notifications",
                "file-delivery",
                "presence",
                "inbox",
                "profile",
            }
            if expected <= {row["metric"]["job"].removeprefix("simplechat/") for row in count}:
                print("Grafana trace, TraceQL metrics, Loki correlation and ten services passed")
                return


async def check_messages(
    api: httpx.AsyncClient, sender: Headers, reader: Headers, chat_id: str, traces: bool
) -> None:
    path = f"chats/{chat_id}"
    ticket = (await api.post("sessions/ws-tickets", headers=reader)).raise_for_status().json()
    async with (
        asyncio.timeout(60),
        websockets.connect("ws://api:8000/v1/events", additional_headers=CLIENT, proxy=None) as ws,
    ):
        await ws.send(json.dumps({"ticket": ticket["ticket"]}))
        if json.loads(await ws.recv())["type"] != "ready":
            raise RuntimeError("Realtime did not acknowledge the ticket")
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
            if hint["type"] == "chat.changed" and hint["chat_id"] == chat_id:
                if hint["last_event_seq"] != message["created_seq"]:
                    raise RuntimeError("Unexpected realtime cursor")
                break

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
        )

    delta = (await api.get(path + "/events?after=0", headers=reader)).raise_for_status().json()
    [copy] = delta["messages"]
    if copy["message_id"] != message["message_id"] or copy["text"] != body["text"]:
        raise RuntimeError("Realtime hint did not lead to the sent message")
    [chat] = (await api.get("chats", headers=reader)).raise_for_status().json()["items"]
    if chat["unread_count"] != 1:
        raise RuntimeError("Missing unread message")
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


async def check_download_trace(file: httpx.Response, forbidden: list[str]) -> None:
    trace_id = file.headers.get("x-trace-id")
    if not trace_id:
        raise RuntimeError("Missing File Delivery trace ID")
    expected = {
        ("file-delivery", "GET /v1/messages/{message_id}/attachment"),
        ("identity", "POST /internal/resolve"),
        ("chat", "POST /internal/files/resolve"),
    }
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
                raise RuntimeError("Sensitive data in File Delivery trace")
            observed = {
                (attr["value"]["stringValue"], span["name"])
                for batch in trace.json()["batches"]
                for attr in batch["resource"]["attributes"]
                if attr["key"] == "service.name"
                for scope in batch["scopeSpans"]
                for span in scope["spans"]
            }
            if expected <= observed:
                print("File Delivery, Identity and Chat share one download trace")
                return


async def check_media(
    api: httpx.AsyncClient, sender: Headers, reader: Headers, chat_id: str, traces: bool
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
        await check_download_trace(
            file,
            [
                reader["Authorization"].split()[1],
                reader["X-Session-Id"],
                message["message_id"],
                grant["asset_id"],
                chat_id,
                request["name"],
            ],
        )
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


async def main(codes: list[str], media: bool, traces: bool, calls: bool) -> None:
    async with httpx.AsyncClient(base_url=API, headers=CLIENT, timeout=15, trust_env=False) as api:
        for path in (
            "profiles",
            "profiles/export",
            "profiles/lookup",
            "inbox/snapshot",
            "files/resolve",
            "calls/live",
            "calls/peers",
            "calls/web-push-claim",
            "web-push/ring",
            "voip/ring",
            "voip/verify",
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
        await check_messages(api, sender, reader, chat["chat_id"], traces)
        if calls:
            await check_calls(api, sender, reader, chat["chat_id"])
        if media:
            await check_media(api, sender, reader, chat["chat_id"], traces)

        # Unbinding requires a live iOS session but never calls the APNs provider.
        (await api.delete("notifications/device", headers=reader)).raise_for_status()
        (await api.delete("sessions/" + reader["X-Session-Id"], headers=reader)).raise_for_status()
        for method, path in (
            ("GET", "me"),
            ("GET", "chats"),
            ("GET", "presence"),
            ("DELETE", "notifications/device"),
        ):
            if (await api.request(method, path, headers=reader)).status_code != 401:
                raise RuntimeError(f"Revoked credentials still work on {path}")
        print("Gateway isolation, device removal and immediate session revocation passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--media", action="store_true", help="Also test MinIO and ClamAV")
    parser.add_argument("--calls", action="store_true", help="Check an enabled call pilot")
    parser.add_argument(
        "--traces", action="store_true", help="Verify Grafana and all three signals"
    )
    options = parser.parse_args()
    asyncio.run(main(demo_invites(), options.media, options.traces, options.calls))
