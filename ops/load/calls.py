"""Measure synthetic signaling and chat traffic on one isolated build at a time."""

import argparse
import asyncio
import json
import re
from collections import Counter
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from time import perf_counter as clock
from time import process_time
from uuid import uuid4

import httpx
import websockets
from check import violations
from fixture import BACKEND, environment
from idle import DETAILS, parse_cgroup
from read_metrics import cpu_metrics, inspect, observers
from run import Load, summary

# Private conversation 1 has no history until the first direct message in the
# standard steady phase. Its two clients already belong to the 300 WSS peers.
CALLER, CALLEE = 200, 201
PAIR = (CALLER, CALLEE)


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


async def receive(socket, expected):
    async with asyncio.timeout(10):
        while True:
            frame = json.loads(await socket.recv())
            if frame["type"] != "ping":
                require(frame["type"] == expected, "Unexpected signaling frame")
                return frame
            await socket.send('{"type":"pong"}')


async def relay(sender, peer, kind, generation, **data):
    frame = {"type": kind, "generation": generation, **data}
    await sender.send(json.dumps(frame))
    actual = await receive(peer, kind)
    require(all(actual.get(k) == v for k, v in frame.items()), "Wrong relayed frame")


async def negotiate(caller, callee, previous=0):
    first, second = await asyncio.gather(receive(caller, "start"), receive(callee, "start"))
    generation = first["generation"]
    require(generation > previous and first == second, "Unexpected generation")
    await relay(caller, callee, "offer", generation, sdp="synthetic-offer")
    await relay(callee, caller, "answer", generation, sdp="synthetic-answer")
    return generation


def route_error(response):
    # Never include query strings, session or call IDs in the report.
    path = re.sub(r"/[0-9a-fA-F-]{36}(?=/|$)", "/{id}", response.request.url.path)
    return f"{response.request.method} {path} {response.status_code}"


def gateway_errors(lines):
    """Keep only fixed categories. Raw Caddy messages can include a URL or credentials."""
    counts = Counter()
    for line in lines.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("logger") != "http.log.error":
            continue
        status = record.get("status")
        if type(status) is not int or not 500 <= status < 600:
            continue
        message = str(record.get("msg", "")).lower()
        reasons = (
            "connection refused",
            "connection reset",
            "no such host",
            "broken pipe",
            "eof",
            "timeout",
            "context canceled",
        )
        reason = next((name for name in reasons if name in message), "other")
        counts[f"{status} {reason}"] += 1
    return dict(counts)


class CallLoad(Load):
    def __init__(self, http, data, tls, endpoint, snapshot, active):
        super().__init__(http, data, tls, endpoint, on_call=self.notify)
        self.snapshot = snapshot
        self.active = active
        self.hints = {user: asyncio.Queue() for user in PAIR}
        self.ready = asyncio.Event()
        self.endpoints = {user: str(uuid4()) for user in PAIR}
        self.measurement = {}
        self.stage = "setup"
        self.operation = "idle"
        self.failures = Counter()
        self.attempts = self.completed = 0

    async def record_response(self, response):
        if response.status_code >= 500:
            self.failures[(self.stage, route_error(response))] += 1

    def notify(self, user, frame):
        if user not in PAIR or not self.active or frame != {"v": 1, "type": "call.changed"}:
            self.errors["unexpected_call_hint"] += 1
        else:
            self.hints[user].put_nowait(clock())

    async def send(self, phase, seq, i, deadline, retry=False):
        await super().send(phase, seq, i, deadline, retry)
        if i == 1:
            self.ready.set()

    async def phase(self, phase, *args):
        self.stage = phase
        await super().phase(phase, *args)

    async def command(self, user, path, op, **extra):
        data = {"endpoint_id": self.endpoints[user], **extra}
        if op != "ticket":
            data["request_id"] = str(uuid4())
        result = await self.api(
            user,
            "/calls" + path,
            payload=data,
            method="POST",
            label=f"call.{op}",
        )
        require(result, "Call operation failed")
        return result

    async def changed(self, operation, started):
        async with asyncio.timeout(10):
            for user in PAIR:
                notified = await self.hints[user].get()
                require(notified >= started, "Stale call hint")
                if user == CALLEE:
                    self.metrics[f"call.{operation}_hint"].append(notified - started)

    async def signal(self, resources, path, user):
        ticket = await self.command(user, path + "/ticket", "ticket")
        socket = await resources.enter_async_context(
            websockets.connect(
                "wss://" + self.endpoint + "/v1/calls/signal",
                ssl=self.tls,
                additional_headers={"X-SimpleChat-Client": "ios"},
                proxy=None,
            )
        )
        await socket.send(json.dumps({"ticket": ticket["ticket"]}))
        await receive(socket, "ready")
        return socket

    async def hold(self, caller, callee, generation, until):
        # Bidirectional synthetic candidates also drive both ping/pong loops.
        while True:
            begin = clock()
            await relay(caller, callee, "ice", generation, candidate="test-a")
            await relay(callee, caller, "ice", generation, candidate="test-b")
            self.metrics["call.ice_roundtrip"].append(clock() - begin)
            if clock() >= until:
                return
            await asyncio.sleep(min(1, max(0, until - clock())))

    async def call(self, start, duration):
        self.operation = "history"
        async with asyncio.timeout(10):
            await self.ready.wait()
        self.operation = "create"
        self.attempts += 1
        begin = clock()
        snapshot = await self.command(
            CALLER,
            "",
            "create",
            chat_id=self.chats[1],
            membership_id=str(self.members[1, CALLER]),
        )
        cid = snapshot["call"]["call_id"]
        path = "/" + cid
        await self.changed("create", begin)
        self.operation = "current"
        incoming = await self.api(CALLEE, "/calls/current", label="call.current")
        require(incoming and incoming["call"]["call_id"] == cid, "Missing incoming call")
        self.operation = "accept"
        begin = clock()
        reply = await self.command(CALLEE, path + "/accept", "accept")
        require(reply["call"]["selected"], "Callee lost the call")
        await self.changed("accept", begin)
        async with AsyncExitStack() as resources:
            self.operation = "signal"
            a = await self.signal(resources, path, CALLER)
            b = await self.signal(resources, path, CALLEE)
            generation = await negotiate(a, b)
            self.metrics["call.accept_to_answer"].append(clock() - begin)
            await self.hold(a, b, generation, start + duration / 2)
            self.operation = "reconnect"
            begin = clock()
            await b.close()
            b = await self.signal(resources, path, CALLEE)
            generation = await negotiate(a, b, generation)
            self.metrics["call.reconnect"].append(clock() - begin)
            await self.hold(a, b, generation, start + duration - 0.25)
            self.operation = "end"
            begin = clock()
            ended = await self.command(CALLER, path + "/end", "end")
            require(ended["call"] is None, "Call did not end")
            await self.changed("end", begin)
            await asyncio.gather(receive(a, "ended"), receive(b, "ended"))
        self.completed += 1
        self.operation = "done"

    async def exercise(self, start, duration):
        # Let the text workload finish even if signaling fails.
        try:
            await self.call(start, duration)
        except Exception as error:
            self.errors[f"call.{self.operation}.{type(error).__name__}"] += 1

    @asynccontextmanager
    async def measured(self, duration):
        first, _ = await self.snapshot()
        start = clock()
        process = process_time()
        try:
            async with asyncio.TaskGroup() as jobs:
                if self.active:
                    jobs.create_task(self.exercise(start, duration))
                yield
        finally:
            elapsed = clock() - start
            generator = process_time() - process
            last, memory = await self.snapshot()
            cpu = cpu_metrics(first, last, 0)
            self.measurement = {
                "seconds": round(elapsed, 3),
                "generator_cpu_seconds": round(generator, 4),
                "stack_cpu_percent": round(100 * cpu["stack_seconds"] / elapsed, 3),
                "cpu_percent": {
                    role: round(100 * value / elapsed, 3) for role, value in cpu["seconds"].items()
                },
                "memory": memory,
            }

    async def workload(self, smoke):
        async with self.measured(8 if smoke else 960):
            await super().workload(smoke)

    async def wait_for_display(self):
        require(self.accepted, "No messages accepted")
        for _ in range(200):
            if self.accepted.keys() <= self.visible.keys():
                return
            await asyncio.sleep(0.05)
        raise TimeoutError("Delivery incomplete")

    async def pair(self, db, seconds):
        self.stage = "warmup"
        for user in PAIR:
            await self.connect(user)
        await self.send("warmup", 0, 1, clock())
        await self.wait_for_display()
        self.stage = "pair"
        async with self.measured(seconds):
            begin = clock()
            async with asyncio.TaskGroup() as jobs:
                for seq in range(seconds):
                    deadline = begin + seq
                    await asyncio.sleep(max(0, deadline - clock()))
                    jobs.create_task(self.send("pair", seq, 1, deadline))
                await asyncio.sleep(max(0, begin + seconds - clock()))
        await self.wait_for_display()
        for key, (phase, start, text) in self.accepted.items():
            received, body = self.visible[key]
            require(body == text, "Unexpected message")
            self.metrics[phase + ".display"].append(received - start)
        count = await db.fetchval("SELECT count(*) FROM messages")
        require(count - 100199 == len(self.accepted) == seconds + 1, "Wrong message count")
        return {"rows": count, "wss": len(self.sockets)}

    def profile(self):
        return {
            "active_call": self.active,
            "call_attempts": self.attempts,
            "call_completed": self.completed,
            "wss": len(self.sockets),
            "resources": self.measurement,
            "http_failures": [
                {"phase": phase, "operation": op, "count": value}
                for (phase, op), value in self.failures.items()
            ],
            "errors": dict(self.errors),
            "http": dict(self.statuses),
            "accepted": len(self.accepted),
            "delivered": len(self.visible),
            "milliseconds": {k: summary(v) for k, v in self.metrics.items()},
        }


async def measure(options, report):
    async with (
        environment(None, calls=True, backend=options.root / "backend") as (
            db,
            data,
            tls,
            endpoint,
            stack,
        ),
        httpx.AsyncClient(
            base_url="https://" + endpoint, verify=tls, trust_env=False, timeout=10
        ) as http,
    ):
        services = (await stack.compose("config", "--services")).splitlines()
        roles = ("realtime", "calls") if "calls" in services else ("realtime",)
        report["backend_sha256"] = stack.source
        report["images"] = {}
        for role in roles:
            cid = await stack.compose("ps", "--status", "running", "-q", role)
            report["images"][role] = await inspect(stack, "inspect", "--format", "{{.Image}}", cid)
        # The first failed readiness probe is retried in five seconds.
        await asyncio.sleep(6)
        async with observers(stack, memory_roles=roles) as sample:
            load = CallLoad(http, data, tls, endpoint, sample, not options.no_calls)
            http.event_hooks["response"].append(load.record_response)
            try:
                if options.profile == "pair":
                    report.update(await load.pair(db, options.seconds))
                else:
                    await load.run(options.smoke)
                    await load.close()
                    report.update(await load.report(db, options.smoke, stack))
                    report["violations"] = list(violations(report))
            finally:
                if not load.closing:
                    await load.close()
                report.update(load.profile())
                report["last_phase"] = load.stage
                report["last_operation"] = load.operation
                if load.failures:
                    report["gateway_errors"] = {}
                    for role in ("api", "web"):
                        try:
                            lines = await stack.compose(
                                "logs", "--no-color", "--no-log-prefix", "--tail=500", role
                            )
                            report["gateway_errors"][role] = gateway_errors(lines)
                        except RuntimeError:
                            report["gateway_errors"][role] = None
        # Snapshot outside the timed interval. Some hosts deny PSS access.
        report["cgroup_memory_bytes"] = {}
        for role in roles:
            data = parse_cgroup(await stack.compose("exec", "-T", role, *DETAILS))
            report["cgroup_memory_bytes"][role] = data["memory"] if data else None


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=BACKEND.parent, help="Checkout to build")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--profile", choices=["pair", "stress"], required=True)
    parser.add_argument("--no-calls", action="store_true", help="Negotiate calls but keep idle")
    parser.add_argument("--smoke", action="store_true", help="Short stress profile")
    parser.add_argument("--seconds", type=int, default=10, help="Duration of the pair profile")
    opts = parser.parse_args(argv)
    if opts.seconds < 2:
        parser.error("--seconds must be at least 2")
    if opts.smoke and opts.profile != "stress":
        parser.error("--smoke requires --profile stress")
    return opts


async def main():
    options = parse_args()
    report = {"profile": options.profile, "smoke": options.smoke}
    try:
        await measure(options, report)
    except Exception as error:
        report["failure"] = type(error).__name__
        raise
    finally:
        options.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        print(options.output, report.get("errors"), report.get("violations"), flush=True)
    if report["errors"] or report.get("violations"):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
