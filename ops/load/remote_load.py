"""Drive Inbox and Presence over SSH. Only the server creates projects and reconciles writes."""

import argparse
import asyncio
import json
import os
import select
import shlex
import signal
import socket
import ssl
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from time import monotonic_ns, perf_counter, process_time
from uuid import UUID, uuid4

import httpx
from client_metrics import observe_pool
from fixture import Stack
from run import summary
from send_audit import Send

PREFIX = "SC-LOAD "
SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=20"]


@asynccontextmanager
async def coordinator_guard():
    """Unwind the disposable project even if the SSH pipe breaks during seed."""
    if not os.getenv("SSH_CONNECTION") or sys.stdin.isatty():
        raise RuntimeError("The coordinator requires a private SSH session")
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    poll = select.poll()
    poll.register(sys.stdin.fileno(), select.POLLHUP | select.POLLERR)

    def interrupt():
        if not task.cancelling():
            task.cancel()

    async def watch():
        while not poll.poll(0):  # noqa: ASYNC110 - watch hangup without consuming stdin
            await asyncio.sleep(1)
        interrupt()

    signals = (signal.SIGHUP, signal.SIGTERM)
    for sig in signals:
        loop.add_signal_handler(sig, interrupt)
    observer = asyncio.create_task(watch())
    try:
        yield
    finally:
        for sig in signals:
            loop.remove_signal_handler(sig)
        observer.cancel()
        await asyncio.gather(observer, return_exceptions=True)


async def clock_offset():
    """Best RTT bounds the uncertainty of the client's timestamp on the Pi."""
    estimates = []
    for _ in range(5):
        begin = monotonic_ns() // 1000
        client = await request("clock", None)
        end = monotonic_ns() // 1000
        estimates.append((end - begin, (end + begin) // 2 - client))
    rtt, offset = min(estimates)
    return {"rtt_us": rtt, "offset_us": offset}


async def request(kind, payload, budget=90, *, on_responses=None):
    # stdout is a private pipe to the SSH client. Never log the wire format.
    if sys.stdout.isatty() or not os.getenv("SSH_CONNECTION"):
        raise RuntimeError("The coordinator requires a private SSH session")
    print(PREFIX + json.dumps([kind, payload]), flush=True)
    async with asyncio.timeout(budget):
        line = await asyncio.to_thread(sys.stdin.readline)
        if on_responses:
            if line.strip() != "responses":
                raise RuntimeError("Missing end of HTTP marker")
            on_responses()
            line = await asyncio.to_thread(sys.stdin.readline)
    if not line:
        raise RuntimeError("Generator disconnected")
    return json.loads(line)


async def initialize(stack, endpoint, data, profiles):
    headers, chats, users, members = data
    if not (stack.name.startswith("sc-load-") and len(headers) == 300 and len(chats) == 250):
        raise RuntimeError("Expected disposable fixture")
    port = await stack.port("web", 8443)
    if endpoint != f"localhost:{port}":
        raise RuntimeError("Unexpected test endpoint")
    cert = await stack.compose(
        "exec", "-T", "web", "cat", "/data/caddy/pki/authorities/local/root.crt"
    )
    return await request(
        "init",
        [
            port,
            cert,
            headers,
            chats,
            users,
            [[i, j, str(v)] for (i, j), v in members.items()],
            profiles,
        ],
    )


async def generate(load, case, seconds, rate, strict, *, on_responses=None):
    payload = [case, seconds, rate, strict, load.traffic.diagnostics]
    if on_responses:
        reply = await request("topology_writes", payload, seconds + 150, on_responses=on_responses)
    else:
        reply = await request("writes", payload, seconds + 150)
    load.sends = [Send(**row) for row in reply["sends"]]
    load.traffic.traces = {k: tuple(v) for k, v in reply["traces"].items()}
    load.traffic.timings = reply.get("timings", {})
    load.errors.update(reply["result"]["errors"])
    load.remote_result = reply["result"]
    load.generator_bounds = reply.get("bounds")
    if (
        len(load.sends) != (0 if case == "profile" else seconds * rate)
        or sum(bool(s.ack) for s in load.sends) != load.remote_result["accepted"]
    ):
        raise RuntimeError("Incomplete generator sample")
    return reply["generator_seconds"]


async def latency(http):
    values = []
    for _ in range(15):
        begin = perf_counter()
        response = await http.get("/v1/sessions/current", headers={"X-SimpleChat-Client": "ios"})
        if response.status_code != 401:
            raise RuntimeError("Expected unauthorized response")
        values.append(perf_counter() - begin)
    return summary(values)


async def stop(child):
    if child.returncode is None:
        child.terminate()
        try:
            async with asyncio.timeout(10):
                await child.wait()
        except TimeoutError:
            child.kill()
            await child.wait()


@asynccontextmanager
async def tunnel(host, payload):
    port, cert, headers, chats, users, members, profiles = payload
    if not isinstance(port, int) or not 1024 <= port <= 65535:
        raise ValueError("Invalid test port")
    data = headers, chats, users, {(i, j): UUID(v) for i, j, v in members}
    tls = ssl.create_default_context(cadata=cert + "\n")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        local = sock.getsockname()[1]
    command = [
        *SSH,
        "-o",
        "ExitOnForwardFailure=yes",
        "-N",
        "-L",
        f"127.0.0.1:{local}:127.0.0.1:{port}",
        "--",
        host,
    ]
    child = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.DEVNULL)
    endpoint = f"localhost:{local}"
    try:
        async with httpx.AsyncClient(
            base_url="https://" + endpoint, verify=tls, timeout=30, trust_env=False
        ) as http:
            async with asyncio.timeout(60):
                while child.returncode is None:
                    try:
                        await http.get("/health")
                        break
                    except httpx.ConnectError:
                        await asyncio.sleep(0.5)
                else:
                    raise RuntimeError("No SSH tunnel")
            yield (http, data, tls, endpoint), profiles
    finally:
        await stop(child)


async def serve(host, process, payload):
    from inbox import DiagnosticLoad

    async with tunnel(host, payload) as (params, profiles), AsyncExitStack() as cleanup:
        presence = None
        reply = await latency(params[0])
        while True:
            process.stdin.write((json.dumps(reply) + "\n").encode())
            await process.stdin.drain()
            while line := await process.stdout.readline():
                if line.startswith(PREFIX.encode()):
                    break
                print(line.decode().strip(), flush=True)
            else:
                raise RuntimeError("Coordinator disconnected")
            kind, payload = json.loads(line[len(PREFIX) :])
            if kind == "report":
                return payload
            if kind == "clock":
                reply = monotonic_ns() // 1000
                continue
            if kind == "realtime":
                if presence is None:
                    from realtime_traffic import RealtimeTraffic

                    presence = RealtimeTraffic(*params)
                    cleanup.push_async_callback(presence.close)
                reply = await presence.command(payload)
                continue
            if kind == "presence":
                if presence is None:
                    from presence_traffic import PresenceTraffic

                    presence = PresenceTraffic(*params)
                    cleanup.push_async_callback(presence.close)
                reply = await presence.command(payload)
                continue
            load = DiagnosticLoad(*params)
            if kind == "warmup":
                await load.samples("combined", 1)
                reply = load.result()
            elif kind in ("writes", "topology_writes"):
                case, seconds, rate, strict, load.traffic.diagnostics = payload
                start = process_time()
                end = None

                def mark_responses():
                    nonlocal end
                    end = monotonic_ns() // 1000
                    process.stdin.write(b"responses\n")

                await load.writes(
                    case,
                    seconds,
                    profiles,
                    rate,
                    strict=strict,
                    on_responses=mark_responses if kind == "topology_writes" else None,
                )
                if end is None:
                    end = monotonic_ns() // 1000
                else:
                    await process.stdin.drain()
                reply = {
                    "bounds": [round(load.traffic.begin * 1_000_000), end],
                    "result": load.result(),
                    "sends": [asdict(s) for s in load.sends],
                    "traces": load.traffic.traces,
                    "timings": load.traffic.timings,
                    "generator_seconds": round(process_time() - start, 6),
                }
            else:
                raise RuntimeError("Invalid coordinator message")


async def drive():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--ssh", required=True)
    parser.add_argument(
        "--root", required=True, help="Checkout on server, absolute or relative to home"
    )
    parser.add_argument("--python", default="backend/.venv/bin/python")
    parser.add_argument("--output", type=Path, required=True)
    pilots = parser.add_mutually_exclusive_group()
    pilots.add_argument("--presence-pilot", action="store_true")
    pilots.add_argument("--realtime-pilot", action="store_true")
    args, options = parser.parse_known_args()
    settings = Stack(None)
    pilot = "realtime" if args.realtime_pilot else "presence" if args.presence_pilot else "inbox"
    target = "." + pilot + "-" + uuid4().hex + ".json"
    command = [
        "env",
        *(
            [
                f"LOAD_SESSION={settings.session_mode}",
                f"LOAD_SESSION_WORKLOAD={settings.session_workload}",
            ]
            if settings.session_mode
            else []
        ),
        f"LOAD_CHAT_READ={settings.read_mode}",
        f"LOAD_CHAT_ACCESS={settings.access_owner}",
        *(
            [
                f"LOAD_PROFILE_OWNER={settings.profile_owner}",
                f"LOAD_PROFILE_SESSION_OWNER={settings.env['SIMPLECHAT_PROFILE_SESSION_OWNER']}",
            ]
            if settings.profile_owner
            else []
        ),
        f"LOAD_CHAT_WORKERS={settings.chat_workers}",
        f"LOAD_CHAT_SEND_CONCURRENCY={settings.send_concurrency}",
        *(
            [
                "LOAD_PRESENCE_SESSION_OWNER="
                + settings.env.get("SIMPLECHAT_PRESENCE_SESSION_OWNER", "session"),
            ]
            if args.presence_pilot or args.realtime_pilot
            else []
        ),
        args.python,
        "-u",
        "ops/load/inbox.py" if pilot == "inbox" else f"ops/load/{pilot}_pilot.py",
        *options,
        "--remote-generator",
        "--output",
        target,
    ]
    remote = "cd " + shlex.quote(args.root) + " && exec " + shlex.join(command)
    child = await asyncio.create_subprocess_exec(
        *SSH,
        "--",
        args.ssh,
        remote,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        limit=64 * 1024 * 1024,
    )
    try:
        while line := await child.stdout.readline():
            if line.startswith(PREFIX.encode()):
                kind, payload = json.loads(line[len(PREFIX) :])
                if kind == "init":
                    payload = await serve(args.ssh, child, payload)
                elif kind != "report":
                    raise RuntimeError("Missing initialization")
                args.output.write_text(json.dumps(payload, indent=2) + "\n")
                return await child.wait()
            print(line.decode().strip(), flush=True)
        raise RuntimeError("Coordinator exited without a report")
    finally:
        child.stdin.close()
        await stop(child)


if __name__ == "__main__":
    with observe_pool():
        sys.exit(asyncio.run(drive()))
