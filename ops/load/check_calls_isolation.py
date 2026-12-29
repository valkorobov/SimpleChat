"""Stop and recover Calls in a disposable local sc-calls* Compose project.

Requires COMPOSE_PROJECT_NAME, SIMPLECHAT_E2E_CLI, SIMPLECHAT_BASE_URL and
enabled calls, video and typing. Creates two synthetic accounts and a chat.
Pass --replicas with the stack's original build and environment to also start
a second, independently addressable Calls and Realtime for the duration.
"""

import argparse
import asyncio
import json
import os
import re
import runpy
import ssl
import subprocess
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import websockets
from calls import negotiate, receive, require
from websockets.exceptions import InvalidStatus

IOS = {"X-SimpleChat-Client": "ios"}
EVENTS = "events?calls=1&video=1&typing=1&presence=1"
PREFIX = "simplechat_chat_changes:{calls}:"
DRAIN = PREFIX + "drain"
REGISTER = runpy.run_path(str(Path(__file__).resolve().parents[1] / "check-services.py"))[
    "register"
]


async def docker(*args):
    # Avoid blocking the foreground socket's ping/pong loop during restarts.
    data = await asyncio.to_thread(
        subprocess.check_output, ["docker", *args], timeout=90, text=True
    )
    return data.strip()


class Project:
    def __init__(self):
        self.name = os.environ["COMPOSE_PROJECT_NAME"]
        self.origin = os.environ["SIMPLECHAT_BASE_URL"].rstrip("/")
        cli = Path(os.environ["SIMPLECHAT_E2E_CLI"]).resolve(strict=True)
        require(re.fullmatch(r"sc-calls[a-z0-9-]*", self.name), "Use a disposable sc-calls project")
        require(re.fullmatch(r"https://localhost:[0-9]+", self.origin), "Use HTTPS on localhost")
        self.backend = cli.parent / "backend"

    async def compose(self, *args):
        return await docker(
            "compose",
            "--project-directory",
            str(self.backend),
            "-p",
            self.name,
            "-f",
            str(self.backend / "compose.yaml"),
            *args,
        )

    async def redis(self, *args):
        return await self.compose("exec", "-T", "redis", "redis-cli", "--raw", *args)

    async def verify(self):
        address = await self.compose("port", "web", "8443")
        require(address == "127.0.0.1:" + self.origin.rsplit(":", 1)[1], "Wrong Compose target")
        for role in ("calls", "realtime", "api"):
            running = await self.compose("ps", "--status", "running", "-q", role)
            require(len(running.splitlines()) == 1, f"Expected one running {role}")
        require(await self.redis("EXISTS", DRAIN) == "0", "Existing maintenance window")
        cert = await self.compose(
            "exec", "-T", "web", "cat", "/data/caddy/pki/authorities/local/root.crt"
        )
        return ssl.create_default_context(cadata=cert)

    async def verify_rpc(self):
        # Exercise the actual Compose environments. Keep credentials inside each
        # process. An authorized request with no body must reach input validation.
        probe = """
import os
import httpx

role = os.environ["SIMPLECHAT_SERVICE"]
if role == "calls":
    if os.getenv("SIMPLECHAT_INTERNAL_TOKEN"):
        raise RuntimeError("Unexpected shared credential")
    routes = {
        "identity:8000/internal/resolve": "CALLS_IDENTITY",
        "identity:8000/internal/push/session": "CALLS_IDENTITY",
        "identity:8000/internal/calls/live": "CALLS_IDENTITY",
        "chat:8000/internal/calls/peers": "CALLS_CHAT",
        "notifications:8000/internal/voip/verify": "VOIP",
        "notifications:8000/internal/voip/ring": "VOIP",
        "notifications:8000/internal/web-push/ring": "WEB_CALL",
    }
else:
    routes = {"calls:8000/internal/calls/web-push-claim": "WEB_CALL"}
with httpx.Client(trust_env=False) as client:
    for path, key in routes.items():
        other = "VOIP" if key != "VOIP" else "WEB_CALL"
        for name, expected in ((other, 403), (key, 422)):
            token = os.environ["SIMPLECHAT_" + name + "_RPC_KEY"]
            status = client.post("http://" + path, headers={"X-Internal-Token": token}).status_code
            if status != expected:
                raise RuntimeError(f"{role} -> {path}: expected {expected}, got {status}")
"""
        for role in ("calls", "notifications"):
            await self.compose("exec", "-T", role, "python", "-c", probe)
        print("Scoped credentials, including the Web Push callback, passed", flush=True)

    @asynccontextmanager
    async def replica(self, role):
        # Without --use-aliases the regular service still handles all Caddy traffic.
        # The second replica is reachable only through its own ephemeral loopback port.
        name = f"{self.name}-check-{role}-{uuid4().hex[:12]}"
        await self.compose(
            "run",
            "--rm",
            "-d",
            "-T",
            "--no-deps",
            "--name",
            name,
            "--publish",
            "127.0.0.1::8000",
            role,
        )
        try:
            address = await docker("port", name, "8000/tcp")
            require(
                re.fullmatch(r"127[.]0[.]0[.]1:[0-9]+", address), "Replica is not loopback-only"
            )
            async with httpx.AsyncClient(trust_env=False) as probe, asyncio.timeout(60):
                while True:
                    try:
                        health = await probe.get(f"http://{address}/health")
                        if health.is_success and health.json().get("service") == role:
                            break
                    except httpx.TransportError:
                        pass
                    await asyncio.sleep(0.5)
            yield address
        finally:
            await docker("stop", name)

    @asynccontextmanager
    async def drain(self):
        owner = uuid4().hex
        result = await self.redis("SET", DRAIN, owner, "NX", "EX", "60")
        require(result == "OK", "Refusing to overwrite maintenance window")
        try:
            yield
        finally:
            release = "if redis.call('GET',KEYS[1])==ARGV[1] then return redis.call('DEL',KEYS[1]) end return 0"
            await self.redis("EVAL", release, "1", DRAIN, owner)


@asynccontextmanager
async def events(api, user, uri, tls, enabled=True):
    ticket = (await api.post("sessions/ws-tickets", headers=user)).raise_for_status().json()
    async with websockets.connect(
        uri + EVENTS,
        ssl=tls,
        additional_headers=IOS,
        proxy=None,
    ) as ws:
        await ws.send(json.dumps({"ticket": ticket["ticket"]}))
        ready = await receive(ws, "ready")
        require(ready.get("presence") and ready.get("typing"), "Enable typing and presence")
        require(
            all(ready.get(key, False) is enabled for key in ("calls", "video")), "Wrong ready flags"
        )
        messages = asyncio.Queue()

        async def watch():
            while True:
                frame = json.loads(await ws.recv())
                if frame["type"] == "ping":
                    await ws.send('{"v":1,"type":"pong"}')
                else:
                    await messages.put(frame)

        async def expect(kind):
            async with asyncio.timeout(12):
                while True:
                    event = await messages.get()
                    if event["type"] == kind:
                        return event
                    require(event["type"] != "call.changed", "Unsolicited call")

        async with asyncio.TaskGroup() as group:
            reader = group.create_task(watch())
            try:
                yield ws, expect
            finally:
                reader.cancel()


async def send(api, user, chat):
    path = "chats/" + chat["chat_id"] + "/messages"
    body = {"kind": "text", "client_message_id": str(uuid4()), "text": "Calls isolation"}
    headers = user | {"X-Membership-Id": chat["membership_id"]}
    return (await api.post(path, headers=headers, json=body)).raise_for_status().json()


async def outage(project, api, uri, tls, chat, caller, recipient, expect, accounts):
    services = ("ps", "-q", "realtime", "api")
    before = sorted((await project.compose(*services)).splitlines())
    target = {key: chat[key] for key in ("chat_id", "membership_id")}
    dial = await command(api, caller, "calls", str(uuid4()), **target)
    cid = dial.raise_for_status().json()["call"]["call_id"]
    await expect("call.changed")
    keys = [PREFIX + "room:" + cid, *(PREFIX + "busy:" + uid for uid in accounts)]
    require(await project.redis("EXISTS", *keys) == "3", "Incomplete call reservation")
    try:
        await project.compose("stop", "calls")
        status = await api.get("calls/current", headers=recipient)
        require(status.status_code == 503, "Calls outage must return 503")
        try:
            async with websockets.connect(
                uri + "calls/signal", ssl=tls, additional_headers=IOS, proxy=None
            ):
                raise RuntimeError("Signal upgrade succeeded without Calls")
        except InvalidStatus as e:
            require(e.response.status_code == 503, "Unexpected upgrade response")
        # A previous successful health snapshot can remain valid for 15 seconds.
        await asyncio.sleep(16)
        async with events(api, caller, uri, tls, False) as (writer, _):
            await expect("presence.changed")
            items = (
                (await api.get("presence", headers=recipient)).raise_for_status().json()["items"]
            )
            require(
                any(i["chat_id"] == chat["chat_id"] and i["online"] for i in items), "Presence lost"
            )
            typing = {
                "v": 1,
                "type": "typing",
                "chat_id": chat["chat_id"],
                "membership_id": chat["membership_id"],
                "active": True,
            }
            await writer.send(json.dumps(typing))
            hint = await expect("typing")
            require(hint["chat_id"] == chat["chat_id"] and hint["active"], "Typing lost")
            message = await send(api, caller, chat)
            hint = await expect("chat.changed")
            require(
                hint["chat_id"] == chat["chat_id"]
                and hint["last_event_seq"] == message["created_seq"],
                "Message lost on the original connection",
            )
            path = "chats/" + chat["chat_id"] + "/events?after=0"
            delta = (await api.get(path, headers=recipient)).raise_for_status().json()
            require(
                message["message_id"] in {m["message_id"] for m in delta["messages"]},
                "Missing delta",
            )
        # No worker can clean up this invitation. Both accounts must become
        # available through the original 30-second Redis lease alone.
        remaining = int(await project.redis("PTTL", keys[0]))
        require(remaining == -2 or 0 <= remaining <= 15_000, "Unexpected reservation TTL")
        await asyncio.sleep(max(0, remaining) / 1000 + 0.2)
        require(await project.redis("EXISTS", *keys) == "0", "Stale room or busy marker")
    finally:
        await project.compose("start", "--wait", "calls")
    require(
        sorted((await project.compose(*services)).splitlines()) == before,
        "Gateway or Realtime recreated",
    )
    print(
        "Calls unavailable: 503, stale flags and room expired, presence, typing and delivery passed",
        flush=True,
    )


async def command(api, user, path, endpoint, **extra):
    body = {"endpoint_id": endpoint, **extra}
    if not path.endswith("/ticket"):
        body["request_id"] = str(uuid4())
    return await api.post(path, headers=user, json=body)


async def signal(resources, uri, tls, ticket):
    socket = await resources.enter_async_context(
        websockets.connect(uri + "calls/signal", ssl=tls, additional_headers=IOS, proxy=None)
    )
    await socket.send(json.dumps({"ticket": ticket}))
    return socket


async def conversation(project, api, uri, tls, chat, caller, recipient, expect, replica=None):
    secondary, signal_uri, event_uri = replica or (api, uri, uri)
    async with events(api, caller, event_uri, None if replica else tls) as (_, second):

        async def changed():
            for listener in (expect, second):
                event = await listener("call.changed")
                require(event == {"v": 1, "type": "call.changed"}, "Unexpected call details")

        left, right = str(uuid4()), str(uuid4())
        target = {key: chat[key] for key in ("chat_id", "membership_id")}
        dial = await command(api, caller, "calls", left, **target)
        cid = dial.raise_for_status().json()["call"]["call_id"]
        path = "calls/" + cid
        try:
            await changed()
            current = (
                (await secondary.get("calls/current", headers=recipient)).raise_for_status().json()
            )
            require(current["call"]["call_id"] == cid, "Missing incoming call")
            if replica:
                attempts = [right, str(uuid4())]
                results = await asyncio.gather(
                    *[
                        command(server, recipient, path + "/accept", endpoint)
                        for server, endpoint in zip((api, secondary), attempts, strict=True)
                    ]
                )
                require(
                    sorted(r.status_code for r in results) == [200, 409],
                    "Call did not have one winner",
                )
                right = next(ep for ep, r in zip(attempts, results, strict=True) if r.is_success)
            else:
                (await command(api, recipient, path + "/accept", right)).raise_for_status()
            await changed()
            async with AsyncExitStack() as resources:
                # The ticket comes from the opposite replica to the socket consuming it.
                first = (
                    (await command(secondary, caller, path + "/ticket", left))
                    .raise_for_status()
                    .json()
                )
                other = (
                    (await command(api, recipient, path + "/ticket", right))
                    .raise_for_status()
                    .json()
                )
                a = await signal(resources, uri, tls, first["ticket"])
                await receive(a, "ready")
                b = await signal(resources, signal_uri, None if replica else tls, other["ticket"])
                await receive(b, "ready")
                await negotiate(a, b)
                replay = await signal(resources, uri, tls, other["ticket"])
                async with asyncio.timeout(5):
                    await replay.wait_closed()
                require(replay.close_code == 1008, "Signal ticket replay")
                async with project.drain():
                    blocked = await command(api, caller, "calls", left, **target)
                    require(
                        blocked.status_code == 403 and blocked.json()["code"] == "call_unavailable",
                        "Drain did not reject creation",
                    )
                    (await command(secondary, caller, path + "/end", left)).raise_for_status()
                    await asyncio.gather(receive(a, "ended"), receive(b, "ended"))
                await changed()
        finally:
            (await command(api, caller, path + "/end", left)).raise_for_status()


async def main(replicas):
    project = Project()
    tls = await project.verify()
    await project.verify_rpc()
    uri = project.origin.replace("https://", "wss://") + "/v1/"
    codes = await project.compose(
        "exec", "-T", "identity", "python", "-m", "simplechat.cli", "demo-invites"
    )
    async with httpx.AsyncClient(
        base_url=project.origin + "/v1/", verify=tls, trust_env=False, headers=IOS
    ) as api:
        first, second = json.loads(codes)["codes"]
        caller, caller_id = await REGISTER(api, first)
        recipient, uid = await REGISTER(api, second)
        chat = (
            (await api.post("chats/direct", headers=caller, json={"account_id": uid}))
            .raise_for_status()
            .json()
        )
        await send(api, caller, chat)
        async with events(api, recipient, uri, tls) as (_, expect):
            await outage(project, api, uri, tls, chat, caller, recipient, expect, (caller_id, uid))
            await asyncio.sleep(7)
            await conversation(project, api, uri, tls, chat, caller, recipient, expect)
            print(
                "Recovered Calls: old and new subscriptions, signaling, ticket replay and drain passed",
                flush=True,
            )

            if replicas:
                async with (
                    project.replica("calls") as calls,
                    project.replica("realtime") as realtime,
                    httpx.AsyncClient(
                        base_url=f"http://{calls}/v1/", headers=IOS, trust_env=False
                    ) as secondary,
                ):
                    await asyncio.sleep(6)
                    await conversation(
                        project,
                        api,
                        uri,
                        tls,
                        chat,
                        caller,
                        recipient,
                        expect,
                        (secondary, f"ws://{calls}/v1/", f"ws://{realtime}/v1/"),
                    )
                print(
                    "Two Calls and Realtime replicas: answer race, hints and cross-replica tickets passed",
                    flush=True,
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--replicas", action="store_true", help="Also verify two replicas per service"
    )
    asyncio.run(main(parser.parse_args().replicas))
