"""Exercise the real gateway, snapshot routing and rollback in disposable Compose stacks."""

import asyncio
import json
import os
from collections import Counter
from uuid import uuid4

import httpx
import websockets
from failures import stopped
from fixture import environment, verify_inbox_mode
from reads import require


async def switch(stack, public, snapshot, mode):
    stack.env.update(
        SIMPLECHAT_CHAT_READ_OWNER=public,
        SIMPLECHAT_INBOX_SNAPSHOT_OWNER=snapshot,
        SIMPLECHAT_INBOX_SNAPSHOT=mode,
    )
    await stack.compose("up", "-d", "--wait", "--no-deps", "inbox", "api")
    await stack.verify_readers()
    await verify_inbox_mode(stack, mode)


async def counters(stack, expected):
    """The probe flushes once per second. Count requests on the actual upstreams."""

    async def read(role):
        raw = await stack.compose("exec", "-T", role, "cat", "/tmp/inbox-metrics.json")
        return {(role, key): row[0] for key, row in json.loads(raw).items() if ".http." in key}

    async with asyncio.timeout(20):
        while True:
            writer, reader = await asyncio.gather(read("chat"), read("chat-read"))
            actual = writer | reader
            if actual == expected:
                return
            require(
                all(n <= expected[key] for key, n in actual.items()),
                f"Unexpected routing counters {actual}, expected {dict(expected)}",
            )
            await asyncio.sleep(0.5)


async def exercise(stack, api, data, tls, endpoint):
    headers, chats, _, members = data
    base = "/v1/chats/" + chats[1]
    receiver = headers[200]
    reader = receiver | {"X-Membership-Id": str(members[1, 200])}
    sender = headers[201] | {"X-Membership-Id": str(members[1, 201])}
    expected = Counter()

    async def send():
        body = {"kind": "text", "text": "synthetic", "client_message_id": str(uuid4())}
        response = await api.post(base + "/messages", headers=sender, json=body)
        require(response.status_code == 201, f"Send returned {response.status_code}")
        retry = await api.post(base + "/messages", headers=sender, json=body)
        require(retry.status_code == 200 and retry.json() == response.json(), "Replay mismatch")
        expected["chat", "write.http.201"] += 1
        expected["chat", "write.http.200"] += 1
        return response.json()

    first = await send()
    mid = first["message_id"]

    async def read(*, reader_stopped=False):
        public = stack.env["SIMPLECHAT_CHAT_READ_OWNER"]
        snapshot = stack.env["SIMPLECHAT_INBOX_SNAPSHOT_OWNER"]
        rows = {}
        for name, path in (
            ("history", base + "/messages"),
            ("context", base + f"/messages/{mid}/context"),
            ("events", base + "/events?after=0"),
            ("origins", base + "/forward-origins"),
            ("snapshot", "/v1/chats"),
        ):
            if name == "origins":
                response = await api.post(path, headers=reader, json={"message_ids": [mid]})
            else:
                response = await api.get(path, headers=receiver)
            owner = snapshot if name == "snapshot" else public
            status = 503 if reader_stopped and owner == "chat-read" else 200
            require(
                response.status_code == status,
                f"{name} via {owner} returned {response.status_code}, expected {status}",
            )
            if status == 200:
                rows[name] = response.json()
                expected[owner, name + ".http.200"] += 1
        return rows

    baseline = None
    for public, snapshot, mode in (
        ("chat", "chat", "v1"),
        ("chat", "chat-read", "v2"),
        ("chat-read", "chat", "v2-preview"),
        ("chat-read", "chat-read", "v2-preview"),
    ):
        await switch(stack, public, snapshot, mode)
        for _ in range(2):
            rows = await read()
            if baseline is None:
                baseline = rows
                require(len(rows["snapshot"]["items"]) == 200, "Missing chats")
                [row] = rows["history"]["items"]
                require(row["message_id"] == mid, "Wrong message")
                require(
                    [row] == rows["context"]["items"] == rows["events"]["messages"],
                    "Inconsistent history",
                )
            require(rows == baseline, "Read changed after switching owners or warming the cache")
        if stack.read_impl == "python":
            await counters(stack, expected)
        else:
            # The Go image has no Python probes. Take only the reader down to
            # prove which paths use it, including each mixed-owner configuration.
            async with stopped(stack, "chat-read"):
                require(
                    not await stack.compose("ps", "--status", "running", "-q", "chat-read"),
                    "Reader still running during fault injection",
                )
                available = await read(reader_stopped=True)
                require(
                    all(value == baseline[name] for name, value in available.items()),
                    "Writer response changed during reader outage",
                )
            await stack.verify_read_image()
            require(await read() == baseline, "Read changed after reader restart")
        print(f"Verified public={public} snapshot={snapshot} mode={mode}", flush=True)

    # Keep the existing socket open while the reader disappears. The writer and
    # Realtime must continue to accept commands and publish committed changes.
    ticket = (await api.post("/v1/sessions/ws-tickets", headers=receiver)).raise_for_status()
    async with websockets.connect(
        f"wss://{endpoint}/v1/events",
        ssl=tls,
        proxy=None,
        additional_headers={"X-SimpleChat-Client": "ios"},
    ) as ws:
        await ws.send(json.dumps({"ticket": ticket.json()["ticket"]}))
        ready = json.loads(await asyncio.wait_for(ws.recv(), 12))
        require(ready["type"] == "ready", "WSS handshake")
        await stack.compose("stop", "--timeout", "4", "chat-read")
        second = await send()
        async with asyncio.timeout(60):
            while True:
                hint = json.loads(await ws.recv())
                if hint.get("type") == "ping":
                    await ws.send('{"v":1,"type":"pong"}')
                if (
                    hint.get("type") == "chat.changed"
                    and hint["chat_id"] == chats[1]
                    and hint["last_event_seq"] == second["created_seq"]
                ):
                    break
        await read(reader_stopped=True)
    print("Reader stopped, five 503s, writes, idempotency and WSS verified", flush=True)

    stack.read_mode = "off"
    await switch(stack, "chat", "chat", "v1")
    recovered = await read()
    before = {item["chat_id"]: item for item in baseline["snapshot"]["items"]}
    after = {item["chat_id"]: item for item in recovered["snapshot"]["items"]}
    require(before.keys() == after.keys(), "Chat lost during rollback")
    require(
        [key for key, value in before.items() if after[key] != value] == [chats[1]],
        "Unexpected preview changes",
    )
    require(after[chats[1]]["last_message"]["message_id"] == second["message_id"], "Stale preview")
    delta = await api.get(
        base + "/events", params={"after": first["created_seq"]}, headers=receiver
    )
    [change] = delta.raise_for_status().json()["messages"]
    require(change["message_id"] == second["message_id"], "Missed event after rollback")
    require(recovered["history"]["items"] == [row, change], "History changed after rollback")
    print("Rollback without the reader, changed preview and missing event verified", flush=True)


async def main():
    os.environ["LOAD_CHAT_WORKERS"] = "1"
    os.environ["LOAD_CHAT_READ"] = "both"
    diagnostics = os.getenv("LOAD_CHAT_READ_IMPL", "python") == "python"
    async with environment(None, inbox_mode="v1", inbox_diagnostics=diagnostics) as (
        _,
        data,
        tls,
        endpoint,
        stack,
    ):
        async with httpx.AsyncClient(
            base_url="https://" + endpoint, verify=tls, trust_env=False, timeout=15
        ) as api:
            await exercise(stack, api, data, tls, endpoint)
    os.environ["LOAD_CHAT_READ"] = "off"
    async with environment(None) as (_, data, tls, endpoint, stack):
        require(not await stack.compose("ps", "--all", "-q", "chat-read"), "Unexpected reader")
        async with httpx.AsyncClient(
            base_url="https://" + endpoint, verify=tls, trust_env=False, timeout=15
        ) as api:
            headers, chats, _, _ = data
            for path in ("/v1/chats", f"/v1/chats/{chats[1]}/messages"):
                (await api.get(path, headers=headers[200])).raise_for_status()
    print("Clean startup without the Chat Read profile verified", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
