"""Reproduce the ADR-009.6 text workload against an isolated, local API."""

import argparse
import asyncio
import json
import math
import platform
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter as clock
from uuid import UUID, uuid4

import httpx
import websockets
from fixture import add_inbox_mode, environment, writer_metadata
from send_audit import Send, reconcile, wait_for_writers


def summary(values, scale=1000):
    numbers = sorted(values)
    if not numbers:
        return {"n": 0}
    return {
        "n": len(numbers),
        **{
            f"p{pct}": round(scale * numbers[math.ceil(len(numbers) * pct / 100) - 1], 2)
            for pct in (50, 95, 99, 100)
        },
    }


class Load:
    def __init__(self, http, data, tls, endpoint, presence=False, *, typing=False, on_call=None):
        self.http, self.tls, self.endpoint = http, tls, endpoint
        self.presence = presence or typing
        self.typing = typing
        self.on_call = on_call
        self.writers = {}
        self.indications = Counter()
        self.pulses = Counter()
        self.headers, self.chats, self.users, self.members = data
        self.index = {chat: i for i, chat in enumerate(self.chats)}
        self.sockets, self.tasks = [], []
        self.metrics = defaultdict(list)
        self.sizes = defaultdict(list)
        self.accepted, self.visible = {}, {}
        self.idle_seconds = 0
        self.first_after_idle = None
        self.errors, self.statuses = Counter(), Counter()
        self.operations = defaultdict(Counter)
        self.frames = self.retries = self.denied = 0
        self.closing = False
        self.step = "loopback_http"
        self.rows = None
        self.sends = []
        self.audit = None
        self.traffic = None

    async def api(
        self,
        user,
        path,
        *,
        payload=None,
        method="GET",
        expected=200,
        label=None,
        membership=None,
        operation=None,
        submission=None,
    ):
        headers = self.headers[user]
        if membership:
            headers = headers | {"X-Membership-Id": str(membership)}
        begin = clock()
        if operation is None:
            operation = (
                label.rsplit(".", 1)[-1] if label else "denied" if expected == 404 else "other"
            )
        trace = None
        extensions = {}
        if self.traffic:
            extensions["load_timing"] = (self.traffic, operation)
            if self.traffic.diagnostics:
                trace = uuid4().hex
                headers = headers | {"X-Load-Trace": trace}
                extensions["trace"] = self.traffic.observe(trace, begin)
        status = "interrupted"
        try:
            response = await self.http.request(
                method, "/v1" + path, headers=headers, json=payload, extensions=extensions
            )
            status = response.status_code
        except httpx.HTTPError as error:
            status = type(error).__name__
            if operation == "list" and hasattr(self, "list_failures"):
                self.list_failures.append({"source": "client", "status": status})
            self.errors[status] += 1
            self.operations[operation][status] += 1
            return None
        finally:
            end = clock()
            if submission:
                submission.end = end
                submission.status = status
            if self.traffic:
                self.traffic.record(operation, status, begin, end, trace)
        self.statuses[response.status_code] += 1
        self.operations[operation][response.status_code] += 1
        if response.status_code != expected:
            if operation == "list" and hasattr(self, "list_failures"):
                from list_probe import HEADER, decode

                self.list_failures.append(
                    decode(response.headers.get(HEADER))
                    | {"status": status, "http_ms": round((end - begin) * 1000, 3)}
                )
            self.errors[f"expected_{expected}_got_{response.status_code}"] += 1
            return None
        result = response.json()
        if operation in ("me", "search") and self.traffic:
            for name in ("resolve", "lookup"):
                elapsed = response.headers.get(f"X-Load-{name}-Us")
                if elapsed is not None:
                    self.metrics[f"{operation}_{name}_rpc"].append(int(elapsed) / 1e6)
        if trace:
            self.traffic.timings[trace]["json"] = round((clock() - end) * 1_000_000)
        if label:
            self.metrics[label].append(clock() - begin)
            if label.endswith((".list", ".history")):
                self.sizes[label].append(len(response.content))
        return result

    async def connect(self, user, catchup=False, *, stagger=False):
        if stagger:
            # Spread the initial connections over most of a heartbeat interval.
            await asyncio.sleep(0.025 * (1 + user % 20))
        ticket = await self.api(user, "/sessions/ws-tickets", method="POST", operation="ticket")
        if not ticket:
            raise RuntimeError("ticket unavailable")
        params = [
            name + "=1"
            for name, enabled in (
                ("presence", self.presence),
                ("typing", self.typing),
                ("calls", self.on_call is not None),
            )
            if enabled
        ]
        ws = await websockets.connect(
            "wss://" + self.endpoint + "/v1/events" + ("?" + "&".join(params) if params else ""),
            ssl=self.tls,
            additional_headers={"X-SimpleChat-Client": "ios"},
            proxy=None,
        )
        self.sockets.append(ws)
        await ws.send(json.dumps({"ticket": ticket["ticket"]}))
        async with asyncio.timeout(10):
            ready = json.loads(await ws.recv())
            if ready["type"] != "ready" or ready.get("presence", False) != self.presence:
                raise RuntimeError("WSS unavailable")
            if self.on_call is not None and ready.get("calls") is not True:
                raise RuntimeError("Calls were not negotiated")
        if self.typing:
            if ready.get("typing") is not True:
                raise RuntimeError("Typing was not negotiated")
            self.writers[user] = ws
        if catchup:
            begin = clock()
            page = await self.events(user, 0, 100000)
            if page and len(page["events"]) == len(page["messages"]) == 100:
                self.metrics["catchup_100"].append(clock() - begin)
            else:
                self.errors["catchup"] += 1
        self.tasks.append(asyncio.create_task(self.watch(ws, user)))

    def events(self, user, i, after):
        return self.api(
            user, f"/chats/{self.chats[i]}/events?after={after}&limit=100", operation="events"
        )

    async def watch(self, ws, user):
        cursor = 100000 if user < 200 else 0
        try:
            async for frame in ws:
                item = json.loads(frame)
                if item["type"] == "call.changed" and self.on_call is not None:
                    self.on_call(user, item)
                    continue
                if item["type"] == "ping" and self.presence:
                    await ws.send(json.dumps({"v": 1, "type": "pong"}))
                    self.pulses[user] += 1
                    continue
                if item["type"] == "typing":
                    i = self.index[item["chat_id"]]
                    if not self.typing or not 1 <= i <= 50 or user != self.users[i][1]:
                        self.errors["unrelated_typing"] += 1
                    elif item["active"]:
                        self.indications[i] += 1
                    continue
                if item["type"] != "chat.changed":
                    continue
                self.frames += 1
                i = self.index[item["chat_id"]]
                if (i, user) not in self.members:
                    self.errors["unrelated_signal"] += 1
                    continue
                # Only one active second screen per chat. Others consume and check hints.
                if user != self.users[i][1]:
                    continue
                target = int(item["last_event_seq"])
                while cursor < target:
                    page = await self.events(user, i, cursor)
                    if not page or int(page["next_after"]) <= cursor:
                        self.errors["stalled_cursor"] += 1
                        break
                    for msg in page["messages"]:
                        key = msg["message_id"]
                        if key in self.visible:
                            self.errors["duplicate_delivery"] += 1
                        if msg["chat_id"] != self.chats[i]:
                            self.errors["wrong_chat"] += 1
                        self.visible[key] = (clock(), msg["text"])
                    cursor = int(page["next_after"])
        except Exception as error:
            if not self.closing:
                self.errors[type(error).__name__] += 1
        finally:
            if not self.closing:
                self.errors["disconnected"] += 1

    async def send(self, phase, seq, i, deadline, retry=False):
        user = self.users[i][0]
        path = f"/chats/{self.chats[i]}/messages"
        body = {"client_message_id": str(uuid4()), "kind": "text", "text": f"Load · {phase} {seq}"}
        start = clock()
        submission = Send(user, i, body, deadline, start, retry)
        self.sends.append(submission)
        self.metrics[f"{phase}.schedule"].append(start - deadline)
        result = await self.api(
            user,
            path,
            method="POST",
            expected=201,
            payload=body,
            membership=self.members[i, user],
            label=f"{phase}.send",
            submission=submission,
        )
        if not result:
            return
        key = result["message_id"]
        submission.ack = key
        if key in self.accepted or result["client_message_id"] != body["client_message_id"]:
            self.errors["duplicate_ack"] += 1
        self.accepted[key] = (phase, start, body["text"])
        if self.idle_seconds and phase == "steady" and seq == 0:
            self.first_after_idle = key
            self.metrics["after_idle.send"].append(self.metrics["steady.send"][-1])
        if retry:
            repeated = await self.api(
                user,
                path,
                method="POST",
                payload=body,
                membership=self.members[i, user],
                operation="retry",
            )
            if repeated and repeated["message_id"] == key:
                self.retries += 1
            else:
                self.errors["retry"] += 1

    async def samples(self, phase, second):
        group = f"/chats/{self.chats[0]}"
        listing, page = await asyncio.gather(
            self.api(200, "/chats", label=f"{phase}.list"),
            self.api(0, group + "/messages?limit=50", label=f"{phase}.history"),
        )
        if not listing or len(listing["items"]) != 200:
            self.errors["list_size"] += 1
        if not page or len(page["items"]) != 50:
            self.errors["page_size"] += 1
        if second % 5 == 0:
            for path in ("/messages", "/events?after=100000"):
                if await self.api(299, group + path, expected=404):
                    self.denied += 1
                else:
                    self.errors["access_check"] += 1

    async def phase(self, phase, rate, duration, *, private_only=False, retry_at=1, pad=True):
        self.step = phase
        print(phase, rate, "msg/s for", duration, "seconds", flush=True)
        begin = clock()
        private = 0
        async with asyncio.TaskGroup() as jobs:
            for seq in range(rate * duration):
                deadline = begin + seq / rate
                await asyncio.sleep(max(0, deadline - clock()))
                if phase == "warmup" or (not private_only and seq % 20 == 0):
                    i = 0
                else:
                    i = 1 if phase == "single" else private % 50 + 1
                    private += 1
                jobs.create_task(self.send(phase, seq, i, deadline, seq % rate == retry_at))
                if seq % rate == 0:
                    jobs.create_task(self.samples(phase, seq // rate))
                if self.typing and phase != "warmup" and seq % (2 * rate) == 0:
                    jobs.create_task(self.indicate(True))
                if seq and seq % (rate * 60) == 0:
                    print(
                        seq,
                        "scheduled,",
                        len(self.accepted),
                        "accepted,",
                        len(self.visible),
                        "received,",
                        self.errors,
                        summary(self.metrics[phase + ".send"]),
                        flush=True,
                    )
            if pad:
                await asyncio.sleep(max(0, begin + duration - clock()))
        self.metrics[phase + ".elapsed"].append(clock() - begin)

    async def lost_signal(self):
        # A separate screen intentionally ignores all hints. Recover via a periodic HTTP read.
        start = clock()
        await asyncio.sleep(55)
        page = await self.events(3, 0, 100100)
        if page and page["events"]:
            self.metrics["reconciliation"].append(clock() - start)
        else:
            self.errors["reconciliation"] += 1

    async def indicate(self, active):
        # Exercise all 50 direct pairs. The 200 group-only sockets are controls.
        async with asyncio.TaskGroup() as jobs:
            for i in range(1, 51):
                author = self.users[i][0]
                data = {
                    "v": 1,
                    "type": "typing",
                    "chat_id": self.chats[i],
                    "membership_id": str(self.members[i, author]),
                    "active": active,
                }
                jobs.create_task(self.writers[author].send(json.dumps(data)))

    async def workload(self, smoke):
        async with asyncio.TaskGroup() as jobs:
            if not smoke:
                jobs.create_task(self.lost_signal())
            await self.phase("steady", 20, 5 if smoke else 900)
            await self.phase("burst", 60, 3 if smoke else 60)

    async def run(self, smoke, *, idle_seconds=0):
        self.step = "connect"
        self.idle_seconds = idle_seconds
        stagger = self.presence and not smoke
        for pos in range(0, 300, 20):
            if pos != 180:
                await asyncio.gather(
                    *(self.connect(i, stagger=stagger) for i in range(pos, pos + 20))
                )
        await self.phase("warmup", 20, 5)
        self.step = "catchup"
        await asyncio.gather(*(self.connect(i, True) for i in range(180, 200)))
        if len(self.tasks) != 300 or any(t.done() for t in self.tasks):
            raise RuntimeError("300 live sockets required")
        if idle_seconds:
            self.step = "idle"
            # Keep all sockets connected. Use the first scheduled group message
            # as the probe so the workload and deduplication counts stay intact.
            for _ in range(100):
                if self.accepted.keys() <= self.visible.keys():
                    break
                await asyncio.sleep(0.1)
            else:
                raise RuntimeError("Warmup delivery incomplete before idle window")
            print(f"Pausing writes for {idle_seconds} seconds", flush=True)
            await asyncio.sleep(idle_seconds)
        await self.workload(smoke)
        self.step = "delivery"
        if self.typing:
            await self.indicate(False)
        # Keep the clients reading after the last scheduled write. This time is
        # included in each delivery latency, never in the request arrival rate.
        for _ in range(3000 if not smoke else 100):
            if len(self.visible) >= len(self.accepted):
                break
            await asyncio.sleep(0.1)

        if self.presence:
            self.step = "presence"
            # The first 280 sockets have been connected for at least 13 seconds.
            if any(not self.pulses[i] for i in range(300) if not 180 <= i < 200):
                self.errors["missing_heartbeat"] += 1
            for pos in range(0, 300, 20):
                await asyncio.gather(*(self.check_presence(i) for i in range(pos, pos + 20)))

    async def check_presence(self, user):
        # Users 0..199 only share a group. The 100 direct contacts form 50
        # pairs. Account 200's other 199 peers have never connected.
        page = await self.api(user, "/presence", label="presence")
        expected = []
        if user >= 200:
            chat = self.chats[1 + (user - 200) // 2]
            expected = [{"chat_id": chat, "online": True, "last_seen_at": None}]
        if not page or page["items"] != expected:
            self.errors["unexpected_presence"] += 1

    async def close(self):
        self.closing = True
        await asyncio.gather(*(ws.close() for ws in self.sockets), return_exceptions=True)
        await asyncio.gather(*self.tasks)

    async def report(self, db, smoke, stack):
        self.step = "database"
        if self.sends:
            if any(not isinstance(send.status, int) for send in self.sends):
                await wait_for_writers(db)
            self.audit, _ = await reconcile(self, db)
        stored = await db.fetch(
            """
          SELECT id,text FROM messages WHERE id=ANY($1::uuid[])
        """,
            [UUID(k) for k in self.accepted],
        )
        messages = {str(r["id"]): r["text"] for r in stored}
        for key, (_, _, text) in self.accepted.items():
            if messages.get(key) != text:
                self.errors["missing_acknowledged"] += 1
            if key not in self.visible or self.visible[key][1] != text:
                self.errors["missing_display"] += 1
        self.rows = await db.fetchval("SELECT count(*) FROM messages")
        if self.rows != 100199 + len(self.accepted):
            self.errors["unexpected_row_count"] += 1
        if len(self.accepted) != (380 if smoke else 21700):
            self.errors["incomplete_workload"] += 1
        self.step = "drain"
        async with asyncio.timeout(240):
            queues = await stack.drain()
        self.step = "metadata"
        return {
            "queues": queues,
            "sampled_peaks": await stack.peaks(),
            "postgres": await db.fetchval("SHOW server_version"),
            "revision": {
                name: await conn.fetchval("SELECT max(version) FROM simplechat_schema")
                for name, conn in stack.databases.items()
            },
            "database_bytes": sum(
                [
                    await conn.fetchval("SELECT pg_database_size(current_database())")
                    for conn in stack.databases.values()
                ]
            ),
            **self.aggregate(smoke, stack),
        }

    def aggregate(self, smoke, stack):
        """Only local counters and timings, even if the stack stopped responding."""
        metrics = dict(self.metrics)
        for key, (phase, start, text) in self.accepted.items():
            if key in self.visible and self.visible[key][1] == text:
                elapsed = self.visible[key][0] - start
                metrics.setdefault(phase + ".display", []).append(elapsed)
                if key == self.first_after_idle:
                    metrics["after_idle.display"] = [elapsed]
        return {
            "architecture": "compose",
            "trace_ratio": stack.ratio,
            "finished_utc": datetime.now(UTC).isoformat(),
            "smoke": smoke,
            "backend_sha256": stack.source,
            "chat_send_concurrency": stack.send_concurrency,
            "chat_workers": stack.chat_workers,
            "chat_read": stack.read_mode,
            "chat_read_impl": stack.read_impl,
            "chat_read_sha256": stack.reader_source,
            **writer_metadata(stack),
            "python": sys.version.split()[0],
            "os": platform.platform(),
            "wss": len(self.sockets),
            "presence": self.presence,
            "typing": self.typing,
            "typing_pairs": len(self.indications),
            "typing_received": sum(self.indications.values()),
            "pongs": sum(self.pulses.values()),
            "frames": self.frames,
            "denied": self.denied,
            "retries": self.retries,
            "accepted": len(self.accepted),
            "send_audit": self.audit,
            "delivered": len(self.visible),
            "planned": 380 if smoke else 21700,
            "scheduled": sum(
                len(values) for key, values in metrics.items() if key.endswith(".schedule")
            ),
            # check.py expects a numeric count. -1 can never pass the row-count check.
            "rows": self.rows if self.rows is not None else -1,
            "http": dict(self.statuses),
            "operations": dict(self.operations),
            "errors": dict(self.errors),
            "response_bytes": {label: summary(values, 1) for label, values in self.sizes.items()},
            "milliseconds": {label: summary(values) for label, values in metrics.items()},
        }


async def execute(load, options, db, stack):
    report = None
    try:
        try:
            for _ in range(30):
                started = clock()
                response = await load.http.get(
                    "/v1/sessions/current", headers={"X-SimpleChat-Client": "ios"}
                )
                if response.status_code != 401:
                    raise RuntimeError("Unexpected gateway response")
                load.metrics["loopback_http"].append(clock() - started)
            await load.run(options.smoke, idle_seconds=options.idle_seconds)
            load.step = "close"
        finally:
            await load.close()
        report = await load.report(db, options.smoke, stack)
    finally:
        # Preserve evidence before teardown. Never serialize exception messages,
        # request headers, response bodies, session IDs or chat identifiers.
        complete = report is not None
        if not complete:
            load.errors["interrupted"] += 1
            report = load.aggregate(options.smoke, stack)
            report["interrupted_phase"] = load.step
            report["exception_type"] = type(sys.exception()).__name__
        report["complete"] = complete
        report["fetch_wait_ms"] = options.fetch_wait_ms
        report["inbox_mode"] = options.inbox_mode
        report["idle_seconds"] = options.idle_seconds
        output = json.dumps(report, indent=2, ensure_ascii=False)
        options.output.write_text(output + "\n")
    print(output)
    if report["errors"]:
        raise SystemExit(1)


async def main():
    parser = argparse.ArgumentParser()
    add_inbox_mode(parser)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument(
        "--typing", action="store_true", help="Enable presence and typing for 50 pairs"
    )
    parser.add_argument("--presence", action="store_true")
    parser.add_argument(
        "--fetch-wait-ms",
        type=int,
        choices=(500, 1000, 2000),
        help="Override Kafka fetch_max_wait_ms for this disposable stack",
    )
    parser.add_argument(
        "--idle-seconds",
        type=int,
        default=0,
        help="Pause writes after warmup and time the first steady-phase message",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--trace-ratio", type=float, help="Enable the OTLP pipeline and sample 0..1 of root traces"
    )
    options = parser.parse_args()
    if options.trace_ratio is not None and not 0 <= options.trace_ratio <= 1:
        parser.error("--trace-ratio must be between 0 and 1")
    if options.idle_seconds < 0:
        parser.error("--idle-seconds must be non-negative")
    async with environment(
        options.trace_ratio,
        typing=options.typing,
        fetch_wait_ms=options.fetch_wait_ms,
        inbox_mode=options.inbox_mode,
    ) as (
        db,
        data,
        tls,
        endpoint,
        stack,
    ):
        async with httpx.AsyncClient(
            base_url="https://" + endpoint, verify=tls, trust_env=False, timeout=10
        ) as http:
            load = Load(http, data, tls, endpoint, options.presence, typing=options.typing)
            await execute(load, options, db, stack)


if __name__ == "__main__":
    asyncio.run(main())
