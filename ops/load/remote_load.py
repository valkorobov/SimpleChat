"""Drive Inbox, Presence and Realtime over SSH. Only the server creates projects."""

import argparse
import asyncio
import json
import os
import re
import shlex
import signal
import socket
import ssl
import stat
import sys
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic_ns, perf_counter, process_time
from uuid import UUID, uuid4

import httpx
from client_metrics import observe_pool
from fixture import Stack
from run import summary
from send_audit import Send

PREFIX = "SC-LOAD "
SSH = [
    "ssh",
    "-T",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=10",
    "-o",
    "ServerAliveInterval=5",
    "-o",
    "ServerAliveCountMax=2",
]
CONTROL_LIMIT = 64 * 1024 * 1024
SOCKET_TIMEOUT = 10


def write_report(path, report, *, exclusive=False):
    """Keep the previous snapshot intact if serialization or a write fails."""
    path = Path(path)
    tmp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with tmp:
            json.dump(report, tmp, indent=2)
            tmp.write("\n")
        if exclusive:
            os.link(tmp.name, path)
        else:
            os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def report_name(name):
    if not re.fullmatch(r"\.realtime-[a-f0-9]{32}\.json", name):
        raise argparse.ArgumentTypeError("Expected the generated .realtime-<32 hex>.json name")
    return name


def saved_report(name):
    """Read only our own private regular report in the supplied test checkout."""
    fd = os.open(report_name(name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as src:
        info = os.fstat(fd)
        if not (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and not info.st_mode & 0o077
            and 0 < info.st_size <= CONTROL_LIMIT
        ):
            raise RuntimeError("Not a private pilot report")
        report = json.load(src)
    if not isinstance(report, dict) or type(report.get("complete")) is not bool:
        raise RuntimeError("Invalid pilot report")
    return report


@dataclass
class Control:
    reader: asyncio.StreamReader
    active: bool = False


_control = ContextVar("coordinator_control", default=None)


def abort_traffic():
    """Cancel the generator before the Pi begins the potentially slow teardown."""
    control = _control.get()
    if control and control.active:
        control.active = False
        with suppress(OSError):
            print(PREFIX + json.dumps(["abort", None]), flush=True)


@asynccontextmanager
async def cancel_on_signal():
    loop, task = asyncio.get_running_loop(), asyncio.current_task()

    def interrupt():
        if not task.cancelling():
            abort_traffic()
            task.cancel()

    signals = (signal.SIGHUP, signal.SIGTERM)
    for sig in signals:
        loop.add_signal_handler(sig, interrupt)
    try:
        yield interrupt
    finally:
        for sig in signals:
            loop.remove_signal_handler(sig)


@asynccontextmanager
async def coordinator_guard():
    """Unwind the disposable project even if the SSH pipe breaks during seed."""
    if not os.getenv("SSH_CONNECTION") or sys.stdin.isatty():
        raise RuntimeError("The coordinator requires a private SSH session")
    loop = asyncio.get_running_loop()
    fd = sys.stdin.fileno()
    control = Control(asyncio.StreamReader(limit=CONTROL_LIMIT))
    token = _control.set(control)
    try:
        async with cancel_on_signal() as interrupt:
            # A blocked to_thread(stdin.readline) would outlive cancellation and
            # hold asyncio.run() open after SIGTERM. Read only on fd readiness.
            def receive():
                try:
                    chunk = os.read(fd, 65536)
                except OSError:
                    chunk = b""
                if chunk:
                    control.reader.feed_data(chunk)
                else:
                    loop.remove_reader(fd)
                    interrupt()
                    control.reader.feed_eof()

            loop.add_reader(fd, receive)
            try:
                yield
            finally:
                loop.remove_reader(fd)
    finally:
        _control.reset(token)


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
    control = _control.get()

    async def read():
        if control is not None:
            return await control.reader.readline()
        return await asyncio.to_thread(sys.stdin.readline)

    if control is not None and kind == "init":
        control.active = True
    print(PREFIX + json.dumps([kind, payload]), flush=True)
    try:
        async with asyncio.timeout(budget):
            line = await read()
            if on_responses:
                if line.strip() not in ("responses", b"responses"):
                    raise RuntimeError("Missing end of HTTP marker")
                on_responses()
                line = await read()
    except (asyncio.CancelledError, TimeoutError):
        abort_traffic()
        raise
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
        with suppress(ProcessLookupError):
            child.terminate()
        try:
            async with asyncio.timeout(10):
                await child.wait()
        except TimeoutError:
            with suppress(ProcessLookupError):
                child.kill()
            async with asyncio.timeout(5):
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

            # The forwarding connection is independent of the control SSH
            # channel. Stop sending if it dies in the middle of a window.
            async def monitor():
                await child.wait()
                raise RuntimeError("SSH tunnel disconnected")

            async with asyncio.TaskGroup() as jobs:
                watcher = jobs.create_task(monitor())
                try:
                    yield (http, data, tls, endpoint), profiles
                finally:
                    watcher.cancel()
    finally:
        await stop(child)


async def close_traffic(traffic):
    # close_tab removes itself from tabs before starting a close handshake.
    # Take the snapshot first so a stuck handshake can still be aborted.
    tabs = list(getattr(traffic, "tabs", {}).items())
    try:
        async with asyncio.timeout(SOCKET_TIMEOUT):
            await traffic.close()
    except TimeoutError:
        for tab, listener in tabs:
            tab.ws.transport.abort()
            listener.cancel()
        print("Timed out closing generator sockets", file=sys.stderr)


async def next_message(process):
    while line := await process.stdout.readline():
        if line.startswith(PREFIX.encode()):
            return json.loads(line[len(PREFIX) :])
        print(line.decode().strip(), file=sys.stderr, flush=True)
    raise RuntimeError("Coordinator disconnected")


async def serve(host, process, payload):
    # Keep one reader on the control connection while the other SSH tunnel
    # carries traffic. A long-running window must not delay a safety stop.
    commands = asyncio.Queue(maxsize=1)

    async def control():
        while True:
            kind, data = await next_message(process)
            if kind in ("report", "abort"):
                return kind, data
            await commands.put((kind, data))
            await commands.join()  # Resume reading as soon as the worker accepts this command.

    worker = asyncio.create_task(serve_commands(host, process, payload, commands))
    reader = asyncio.create_task(control())
    try:
        done, _ = await asyncio.wait((worker, reader), return_when=asyncio.FIRST_COMPLETED)
        # A safety report may arrive in the same event-loop turn as a
        # disconnect from the load endpoint. Preserve that terminal message.
        if reader not in done:
            await worker  # Propagate generator or tunnel failure.
        kind, data = await reader
    finally:
        reader.cancel()
        worker.cancel()
        await asyncio.gather(reader, worker, return_exceptions=True)
    if kind == "abort":
        # The coordinator still needs to clean up its disposable project.
        async with asyncio.timeout(300):
            kind, data = await next_message(process)
        if kind != "report":
            raise RuntimeError("Missing report after safety stop")
        data.update(complete=False, passed=False)
    return data


async def serve_commands(host, process, payload, commands):
    from inbox import DiagnosticLoad

    async with tunnel(host, payload) as (params, profiles), AsyncExitStack() as cleanup:
        presence = None
        reply = await latency(params[0])
        while True:
            process.stdin.write((json.dumps(reply) + "\n").encode())
            await process.stdin.drain()
            kind, payload = await commands.get()
            commands.task_done()
            if kind == "clock":
                reply = monotonic_ns() // 1000
                continue
            if kind == "realtime":
                if presence is None:
                    from realtime_traffic import RealtimeTraffic

                    presence = RealtimeTraffic(*params)
                    cleanup.push_async_callback(close_traffic, presence)
                reply = await presence.command(payload)
                continue
            if kind == "presence":
                if presence is None:
                    from presence_traffic import PresenceTraffic

                    presence = PresenceTraffic(*params)
                    cleanup.push_async_callback(close_traffic, presence)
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
    pilots.add_argument("--recover", type=report_name, help="Retrieve a saved Realtime report")
    args, options = parser.parse_known_args()
    if args.recover:
        if options or args.output.exists():
            parser.error("Recovery requires a new output file and no pilot options")
        command = [args.python, "-u", "ops/load/remote_load.py", "--export-report", args.recover]
    else:
        command = pilot_command(args, options)
    async with cancel_on_signal():
        return await transfer(args, command)


def pilot_command(args, options):
    settings = Stack(None)
    pilot = "realtime" if args.realtime_pilot else "presence" if args.presence_pilot else "inbox"
    target = "." + pilot + "-" + uuid4().hex + ".json"
    if args.realtime_pilot:
        print("Remote report:", target, file=sys.stderr, flush=True)
    return [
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


async def transfer(args, command):
    remote = "cd -- " + shlex.quote(args.root) + " && exec " + shlex.join(command)
    child = await asyncio.create_subprocess_exec(
        *SSH,
        "--",
        args.ssh,
        remote,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        limit=CONTROL_LIMIT,
    )
    try:
        kind, payload = await next_message(child)
        diagnostic = "--preflight-only" in command or "--setup-only" in command
        if kind == "init" and not args.recover and not diagnostic:
            payload = await serve(args.ssh, child, payload)
        elif kind != "report":
            raise RuntimeError("Missing initialization")
        if args.recover:
            # A disconnected run is never a successful side of an A/B pair.
            payload.update(recovered=True, complete=False, passed=False)
        write_report(args.output, payload, exclusive=bool(args.recover))
        async with asyncio.timeout(30):
            return await child.wait()
    finally:
        child.stdin.close()
        await stop(child)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--export-report":
        if sys.stdout.isatty() or not os.getenv("SSH_CONNECTION"):
            raise RuntimeError("Recovery requires a private SSH session")
        print(PREFIX + json.dumps(["report", saved_report(sys.argv[2])]), flush=True)
        sys.exit(0)
    with observe_pool():
        sys.exit(asyncio.run(drive()))
