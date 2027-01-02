"""A disposable, loopback-only Compose project with real service boundaries."""

import asyncio
import hashlib
import json
import os
import secrets
import socket
import ssl
import subprocess
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from time import monotonic
from uuid import uuid4

import asyncpg
import session_metrics
import topology

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1] / "backend"
GROUPS = {
    "profile.directory.v1",
    "realtime.v1",
    "notifications.v1",
    "media",
    "chat-media",
    "chat.profiles.v1",
}


def add_inbox_mode(parser):
    parser.add_argument(
        "--inbox-mode",
        choices=("v1", "v2", "v2-preview"),
        default="v1",
        help="Select the private snapshot protocol in the disposable Inbox container",
    )


async def verify_inbox_mode(stack, mode):
    actual = await stack.compose(
        "exec", "-T", "inbox", "sh", "-ec", 'echo "${SIMPLECHAT_INBOX_SNAPSHOT:-v1}"'
    )
    if actual != mode:
        raise RuntimeError("The test Inbox container did not use the requested snapshot mode")


def source_digest(paths, backend=BACKEND):
    source = hashlib.sha256()
    for path in sorted(paths):
        source.update(path.relative_to(backend).as_posix().encode() + b"\x00" + path.read_bytes())
    return source.hexdigest()


def go_sources(*packages):
    for package in packages:
        yield package / "go.mod"
        yield package / "go.sum"
        yield from package.rglob("*.sql")
        yield from package.rglob("*.lua")
        yield from (path for path in package.rglob("*.go") if not path.name.endswith("_test.go"))


def writer_metadata(stack):
    if stack.writer_source is None:
        # Older Calls baselines have no separate writer to describe.
        return {}
    # Keep the same fields as the historical A/B reports without a runtime selector.
    return {
        "chat_write": "all",
        "chat_write_impl": "go",
        "chat_write_sha256": stack.writer_source,
        "chat_write_image": stack.writer_image,
        "chat_pool_limits": stack.pool_limits,
    }


class Stack:
    def __init__(self, ratio, *, backend=BACKEND):
        self.backend = backend.resolve()
        self.name = "sc-load-" + secrets.token_hex(8)
        self.storage_topology = None
        self.storage_diagnostics = False
        self.pg_owners = topology.instances(None)
        self.ratio = ratio
        self.env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("COMPOSE_", "SIMPLECHAT_", "LOAD_"))
        }
        # Only explicit benchmark parameters may cross into the disposable stack.
        self.send_concurrency = int(os.getenv("LOAD_CHAT_SEND_CONCURRENCY", "0"))
        if not 0 <= self.send_concurrency <= 128:
            raise ValueError("LOAD_CHAT_SEND_CONCURRENCY must be between 0 and 128")
        self.env["SIMPLECHAT_CHAT_SEND_CONCURRENCY"] = str(self.send_concurrency)
        self.chat_workers = int(os.getenv("LOAD_CHAT_WORKERS", "1"))
        if self.chat_workers not in (1, 2):
            raise ValueError("LOAD_CHAT_WORKERS must be 1 or 2")
        self.env["SIMPLECHAT_CHAT_WORKERS"] = str(self.chat_workers)
        self.read_mode = os.getenv("LOAD_CHAT_READ", "off")
        if self.read_mode not in ("off", "public", "snapshot", "both"):
            raise ValueError("LOAD_CHAT_READ must be off, public, snapshot or both")
        self.access_owner = os.getenv("LOAD_CHAT_ACCESS", "chat")
        if self.access_owner not in ("chat", "chat-read"):
            raise ValueError("LOAD_CHAT_ACCESS must be chat or chat-read")
        self.reader_enabled = self.read_mode != "off" or self.access_owner == "chat-read"
        self.env.update(
            SIMPLECHAT_CHAT_ACCESS_OWNER=self.access_owner,
            SIMPLECHAT_CHAT_READ_OWNER="chat-read"
            if self.read_mode in ("public", "both")
            else "chat",
            SIMPLECHAT_INBOX_SNAPSHOT_OWNER="chat-read"
            if self.read_mode in ("snapshot", "both")
            else "chat",
        )
        if self.reader_enabled:
            self.env["SIMPLECHAT_CHAT_READ_IDENTITY_RPC_KEY"] = secrets.token_hex(32)
            self.env["SIMPLECHAT_CHAT_READ_PASSWORD"] = secrets.token_hex(32)
            for operation in ("READERS", "TYPING", "PRESENCE"):
                self.env[f"SIMPLECHAT_CHAT_READ_{operation}_RPC_KEY"] = secrets.token_hex(32)
        # Split the 15-connection budget between Chat Write and all Chat
        # workers (each Chat worker's budget includes its LISTEN session).
        per_worker = 7 // self.chat_workers
        self.pool_limits = {"chat": per_worker * self.chat_workers, "chat-write": 8}
        self.env.update(
            SIMPLECHAT_CHAT_POOL_SIZE=str(per_worker),
            SIMPLECHAT_CHAT_WRITE_POOL_SIZE="8",
        )
        if self.reader_enabled:
            self.pool_limits["chat-read"] = 15
        for key in (
            "CHAT_WRITE_PASSWORD",
            "CHAT_WRITE_IDENTITY_RPC_KEY",
            "CHAT_WRITE_PROFILE_RPC_KEY",
            "REFRESH_KEY",
            "PROFILE_PASSWORD",
            "INBOX_PASSWORD",
            "PROFILE_DLQ_KEY",
            "INBOX_IDENTITY_RPC_KEY",
            "FILES_IDENTITY_RPC_KEY",
            "PRESENCE_IDENTITY_RPC_KEY",
            "INBOX_RPC_KEY",
            "FILES_RPC_KEY",
            "PROFILE_RPC_KEY",
            "CHAT_PROFILE_RPC_KEY",
            "TYPING_RPC_KEY",
            "CALLS_CHAT_RPC_KEY",
            "CALLS_IDENTITY_RPC_KEY",
            "VOIP_RPC_KEY",
            "WEB_CALL_RPC_KEY",
            "PRESENCE_RPC_KEY",
            "HEARTBEAT_RPC_KEY",
            "S3_READER_KEY",
            "S3_UPLOAD_KEY",
            "PUSH_KEY",
            "INTERNAL_TOKEN",
            "IDENTITY_PASSWORD",
            "MEDIA_PASSWORD",
            "CHAT_PASSWORD",
            "REALTIME_PASSWORD",
            "NOTIFICATIONS_PASSWORD",
            "S3_SECRET_KEY",
            "CHAT_DLQ_KEY",
            "MEDIA_DLQ_KEY",
            "REALTIME_DLQ_KEY",
            "NOTIFICATIONS_DLQ_KEY",
        ):
            self.env["SIMPLECHAT_" + key] = secrets.token_hex(32)
        self.env.update(
            COMPOSE_PROJECT_NAME=self.name,
            SIMPLECHAT_PORT="0",
            SIMPLECHAT_WEB_PORT="0",
            SIMPLECHAT_WEB_ORIGIN="https://localhost:8443",
            LOAD_DB_PASSWORD=secrets.token_hex(32),
        )
        if ratio is not None:
            self.env.update(
                SIMPLECHAT_OTLP_ENDPOINT="http://collector:4318",
                SIMPLECHAT_TRACE_RATIO=str(ratio),
            )
        self.command = [
            "docker",
            "compose",
            "--project-directory",
            str(self.backend),
            "--env-file",
            os.devnull,
            "-p",
            self.name,
            "-f",
            str(self.backend / "compose.yaml"),
            "-f",
            str(HERE / "compose.yaml"),
            "-f",
            str(HERE.parent / "file-delivery-probe.compose.yaml"),
            "--profile",
            "observability",
        ]
        session_metrics.configure(self)
        reader = self.backend / "chat-read-go"
        self.presence_metadata = {}
        self.realtime_probe = False
        self.access_probe = False
        if (owner := os.getenv("LOAD_PRESENCE_SESSION_OWNER")) is not None:
            if owner != "identity" and not (owner == "session" and self.session_mode == "go"):
                raise ValueError("Invalid LOAD_PRESENCE_SESSION_OWNER for the active Session mode")
            self.env["SIMPLECHAT_PRESENCE_SESSION_OWNER"] = owner
        self.profile_owner = os.getenv("LOAD_PROFILE_OWNER")
        self.profile_metadata = {}
        # Calls may be comparing a checkout that predates Go Profile.
        directory = self.backend / "profile-go"
        if self.backend == BACKEND or directory.exists():
            self.profile_metadata.update(
                profile_impl="go",
                profile_sha256=source_digest(go_sources(directory, reader), self.backend),
            )
        if self.profile_owner is not None:
            if self.profile_owner not in {"profile", "identity"} or not self.profile_metadata:
                raise ValueError("LOAD_PROFILE_OWNER must be profile or identity with Go Profile")
            resolver = os.getenv(
                "LOAD_PROFILE_SESSION_OWNER",
                self.env.get("SIMPLECHAT_SESSION_OWNER", "identity"),
            )
            if resolver != "identity" and not (resolver == "session" and self.session_mode == "go"):
                raise ValueError("Invalid LOAD_PROFILE_SESSION_OWNER for the active Session mode")
            self.env.update(
                SIMPLECHAT_PROFILE_OWNER=self.profile_owner,
                SIMPLECHAT_PROFILE_SESSION_OWNER=resolver,
            )
            self.profile_metadata.update(
                profile_owner=self.profile_owner,
                profile_session_owner="local" if self.profile_owner == "identity" else resolver,
            )
        elif "LOAD_PROFILE_SESSION_OWNER" in os.environ:
            raise ValueError("LOAD_PROFILE_SESSION_OWNER requires LOAD_PROFILE_OWNER")
        # Calls may be comparing a checkout that predates Go Inbox.
        self.inbox_metadata = {}
        inbox = self.backend / "inbox-go"
        if self.backend == BACKEND or inbox.exists():
            self.inbox_metadata = {
                "inbox_impl": "go",
                "inbox_sha256": source_digest(go_sources(inbox, reader), self.backend),
            }
        self.notifications_metadata = {}
        notifier = self.backend / "notifications-go"
        if self.backend == BACKEND or notifier.exists():
            self.notifications_metadata = {
                "notifications_impl": "go",
                "notifications_sha256": source_digest(go_sources(notifier, reader), self.backend),
            }
        # A historical Calls comparison can predate the separate Go Media image.
        self.media_metadata = {}
        media = self.backend / "media-go"
        if self.backend == BACKEND or media.exists():
            files = [media / "Dockerfile", *media.rglob("*.c"), *go_sources(media, reader)]
            self.media_metadata = {
                "media_impl": "go",
                "media_sha256": source_digest(files, self.backend),
            }
        self.source = source_digest((self.backend / "src").rglob("*.py"), self.backend)
        self.read_impl = self.reader_source = None
        if self.reader_enabled:
            self.command += ["--profile", "chat-read"]
            self.read_impl = "go"
            self.reader_source = source_digest(go_sources(reader), self.backend)
        self.writer_source = self.writer_image = None
        writer = self.backend / "chat-write-go"
        # Calls comparisons can explicitly build a checkout predating Chat Write.
        if self.backend == BACKEND or writer.exists():
            # The writer imports shared response and session code from chat-read-go.
            files = [writer / "Dockerfile", *go_sources(writer, reader)]
            self.writer_source = source_digest(files, self.backend)
        else:
            self.pool_limits = {"chat": 15 * self.chat_workers}
            del self.env["SIMPLECHAT_CHAT_POOL_SIZE"]
        root = self.backend / "file-delivery-go"
        self.delivery_source = source_digest(
            [
                self.backend / "compose.yaml",
                root / "go.mod",
                root / "go.sum",
                root / "Dockerfile",
                root / ".dockerignore",
                *root.rglob("*.go"),
            ],
            self.backend,
        )

    async def compose(self, *args):
        if getattr(self, "storage", False):
            from storage_guard import run_compose

            process = await run_compose(self, args)
        else:
            process = await asyncio.to_thread(
                subprocess.run,
                [*self.command, *args],
                cwd=self.backend,
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
        if process.returncode:
            # Never include environment values or the rendered Compose config.
            detail = process.stderr.decode(errors="replace")[-1200:]
            for key, value in self.env.items():
                if key.startswith(("LOAD_", "SIMPLECHAT_")) and len(value) >= 32:
                    detail = detail.replace(value, "[redacted]")
            raise RuntimeError(f"Compose {args[0]} failed: {detail}")
        return process.stdout.decode().strip()

    async def verify_inbox_image(self):
        self.inbox_metadata["inbox_image"] = await self.verify_image("inbox")

    async def verify_presence(self):
        image = await self.verify_image("presence")
        module = self.backend / "presence-go"
        source = source_digest(
            [module / "Dockerfile", *go_sources(module, self.backend / "chat-read-go")],
            self.backend,
        )
        return {"impl": "go", "image": image, "source_sha256": source}

    async def verify_realtime(self):
        image = await self.verify_image("realtime")
        directory = self.backend / "realtime-go"
        source = source_digest(
            [directory / "Dockerfile", *go_sources(directory, self.backend / "chat-read-go")],
            self.backend,
        )
        await self.compose("exec", "-T", "realtime", "/usr/local/bin/realtime", "-check-active")
        return {"impl": "go", "owner": "session", "image": image, "source_sha256": source}

    async def restart_realtime(self):
        from storage_guard import verify_project

        verify_project(self)
        if not self.realtime_probe or self.storage:
            raise RuntimeError("Restart requires an isolated compatibility project")
        await self.compose(
            "up", "-d", "--wait", "--no-deps", "--no-build", "--force-recreate", "realtime"
        )
        self.realtime_metadata = await self.verify_realtime()

    async def verify_notifications_image(self):
        self.notifications_metadata["notifications_image"] = await self.verify_image(
            "notifications"
        )

    async def verify_media_image(self):
        self.media_metadata["media_image"] = await self.verify_image("media")

    async def verify_profile(self):
        self.profile_metadata["profile_image"] = await self.verify_image("profile")
        if self.profile_owner is None:
            return
        for service, key in (
            ("api", "SIMPLECHAT_PROFILE_OWNER"),
            ("identity", "SIMPLECHAT_PROFILE_OWNER"),
            ("profile", "SIMPLECHAT_SESSION_OWNER"),
        ):
            expected = self.env["SIMPLECHAT_PROFILE_SESSION_OWNER" if service == "profile" else key]
            if await self.compose("exec", "-T", service, "printenv", key) != expected:
                raise RuntimeError(f"Unexpected {key} in {service}")

    async def verify_image(self, service):
        from read_metrics import inspect

        container = await self.compose("ps", "--status", "running", "-q", service)
        if len(container.splitlines()) != 1:
            raise RuntimeError(f"Expected one running {service} process")
        image, path = (
            await inspect(self, "inspect", "--format", "{{.Image}} {{.Path}}", container)
        ).split()
        expected = await inspect(
            self,
            "image",
            "inspect",
            "--format",
            "{{.Id}}",
            f"{self.name}-{service}-go:local",
        )
        if image != expected or path != "/usr/local/bin/" + service:
            raise RuntimeError(f"Unexpected {service} implementation")
        return image

    async def verify_read_image(self):
        if self.reader_enabled:
            await self.verify_image("chat-read")

    async def verify_readers(self):
        services = (await self.compose("ps", "--status", "running", "--services")).splitlines()
        if ("chat-read" in services) != self.reader_enabled:
            raise RuntimeError("Unexpected Chat Read process configuration")
        if self.access_probe or self.access_owner == "chat-read":
            for service in ("realtime", "presence"):
                owner = await self.compose(
                    "exec", "-T", service, "printenv", "SIMPLECHAT_CHAT_ACCESS_OWNER"
                )
                if owner != self.access_owner:
                    raise RuntimeError(f"Unexpected access owner in {service}")
        for service, key in (
            ("api", "SIMPLECHAT_CHAT_READ_OWNER"),
            ("inbox", "SIMPLECHAT_INBOX_SNAPSHOT_OWNER"),
        ):
            actual = await self.compose("exec", "-T", service, "printenv", key)
            if actual != self.env[key]:
                raise RuntimeError(f"Unexpected {key} in {service}")

    async def verify_writer(self):
        expected = await self.verify_image("chat-write")
        for service, key in (
            ("chat", "SIMPLECHAT_CHAT_POOL_SIZE"),
            ("chat-write", "SIMPLECHAT_CHAT_WRITE_POOL_SIZE"),
            ("chat-write", "SIMPLECHAT_CHAT_SEND_CONCURRENCY"),
        ):
            if await self.compose("exec", "-T", service, "printenv", key) != self.env[key]:
                raise RuntimeError(f"Unexpected {key} in {service}")
        self.writer_image = expected

    async def port(self, name, number):
        address = await self.compose("port", name, str(number))
        host, port = address.rsplit(":", 1)
        if host != "127.0.0.1" or not port.isdecimal():
            raise RuntimeError("Only ephemeral loopback ports are allowed")
        return int(port)

    async def drain(self):
        started = monotonic()
        while True:
            pending = sum(
                [
                    await self.databases[service].fetchval("SELECT count(*) FROM service_outbox")
                    for service in ("identity", "chat", "media")
                ]
            )
            if pending:
                await asyncio.sleep(1)
                continue
            description = await self.compose(
                "exec",
                "-T",
                "kafka",
                "/opt/kafka/bin/kafka-consumer-groups.sh",
                "--bootstrap-server",
                "kafka:9092",
                "--all-groups",
                "--describe",
            )
            groups = {}
            missing = False
            for line in description.splitlines():
                parts = line.split()
                if len(parts) < 7 or parts[0] not in GROUPS:
                    continue
                group, _, _, offset, end, lag, member = parts[:7]
                missing |= member == "-" or not end.isdecimal() or (offset == "-" and end != "0")
                groups[group] = groups.get(group, 0) + (0 if lag == "-" else int(lag))
            if not missing and groups.keys() == GROUPS and not any(groups.values()):
                # The command consumer advances offsets before S3/ClamAV work begins.
                # Re-read both tables after the CLI call to catch those new jobs.
                if getattr(self, "media_pilot", False) and (
                    await self.databases["media"].fetchval("""
                        SELECT EXISTS (SELECT FROM media_jobs
                                       WHERE available_at IS NOT NULL OR lease IS NOT NULL)
                            OR EXISTS (SELECT FROM service_outbox)
                    """)
                    or await self.databases["chat"].fetchval("""
                        SELECT EXISTS (SELECT FROM media_assets WHERE status='processing')
                            OR EXISTS (SELECT FROM service_outbox)
                    """)
                ):
                    await asyncio.sleep(1)
                    continue
                return {
                    "outbox": pending,
                    "lag": groups,
                    "seconds": round(monotonic() - started, 2),
                    "inbox": await self.databases["notifications"].fetchval(
                        "SELECT count(*) FROM service_inbox WHERE consumer='notifications.v1'"
                    ),
                }
            await asyncio.sleep(2)

    async def peaks(self):
        if self.ratio is None:
            return None
        # This Prometheus instance only contains this run. Include warmup and drain.
        values = await self.compose(
            "exec",
            "-T",
            "identity",
            "python",
            "-c",
            """
import httpx, json, math, sys
queries = {
    'outbox': 'max(max_over_time(simplechat_outbox_pending[1h]))',
    'oldest_seconds': 'max(max_over_time(simplechat_outbox_oldest_seconds[1h]))',
    'notifications_lag': 'max_over_time((sum(kafka_consumer_group_lag_ratio{group="notifications.v1"}))[1h:10s])',
    'realtime_lag': 'max_over_time((sum(kafka_consumer_group_lag_ratio{group="realtime.v1"}))[1h:10s])',
    'websockets': 'max(max_over_time(simplechat_websockets[1h]))',
    'profile_lag': 'max_over_time((sum(kafka_consumer_group_lag_ratio{group="profile.directory.v1"}))[1h:10s])',
}
for name, route in [('presence_renew', '/internal/presence/renew'),
                    ('inbox_snapshot', sys.argv[1])]:
    buckets = 'simplechat_http_duration_seconds_bucket{http_route="' + route + '"}'
    queries[name + '_p95_seconds'] = (
        'max_over_time((histogram_quantile(0.95,sum by (le)(rate(' + buckets + '[1m]))))[1h:10s])'
    )
with httpx.Client(base_url='http://prometheus:9090',trust_env=False) as http:
    peaks = {}
    for key,query in queries.items():
        rows = http.get('/api/v1/query',params={'query':query}).raise_for_status().json()['data']['result']
        value = float(rows[0]['value'][1]) if rows else math.nan
        peaks[key] = value if math.isfinite(value) else None
    print(json.dumps(peaks))
""",
            "/internal/inbox/snapshot"
            if self.env.get("SIMPLECHAT_INBOX_SNAPSHOT", "v1") == "v1"
            else "/internal/inbox/snapshot-v2",
        )
        return json.loads(values)


@asynccontextmanager
async def environment(
    ratio,
    *,
    typing=False,
    fetch_wait_ms=None,
    calls=False,
    backend=BACKEND,
    group_calls=False,
    inbox_mode=None,
    inbox_diagnostics=False,
    write_features=False,
    storage=False,
    storage_record=None,
    setup=None,
    guard_simplechat=False,
    storage_diagnostics=False,
    storage_topology=None,
    presence_probe=False,
    realtime_probe=False,
    access_probe=False,
    realtime_browser=False,
    offline_arm64=False,
    transcription=False,
    media_pilot=None,
):
    stack = Stack(ratio, backend=backend)
    if setup is not None and (
        realtime_browser
        or (storage and not guard_simplechat)
        or (not storage and (setup.preflight or guard_simplechat))
    ):
        raise ValueError("Paced setup requires an isolated, guarded storage pilot")
    stack.setup = setup
    stack.storage = storage
    stack.media_pilot = media_pilot
    if media_pilot:
        if not storage or guard_simplechat or setup or backend != BACKEND or realtime_browser:
            raise ValueError("Media benchmarking requires a local disposable project")
        media_pilot.configure(stack)
    stack.transcription = transcription
    stack.realtime_probe = realtime_probe
    stack.access_probe = access_probe
    if realtime_probe:
        if stack.session_mode != "go":
            raise ValueError("Realtime probes require session counters")
        stack.command += ["-f", str(HERE / "realtime-stats.yaml")]
    if access_probe:
        if not realtime_probe or stack.chat_workers != 1:
            raise ValueError("Access counters need a single Chat worker and Realtime probes")
        stack.env["SIMPLECHAT_CHAT_ACCESS_STATS_KEY"] = secrets.token_hex(32)
        stack.command += ["-f", str(HERE / "access-stats.yaml")]
    if realtime_browser or media_pilot:
        if realtime_browser and (
            not realtime_probe or storage or group_calls or backend != BACKEND
        ):
            raise ValueError("The browser test requires a local Realtime project")
        # A browser sends the actual Origin. Pick a free port number before
        # Compose renders the services and verify the binding after startup.
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        stack.env.update(
            SIMPLECHAT_WEB_PORT=str(port),
            SIMPLECHAT_WEB_ORIGIN=f"https://localhost:{port}",
        )
        if realtime_browser:
            stack.command += ["-f", str(HERE / "realtime-browser.yaml")]
    if transcription:
        if not (presence_probe and storage and guard_simplechat):
            raise ValueError("Transcription needs a guarded disposable load project")
        stack.command += ["--profile", "transcription"]
        stack.env.update(
            SIMPLECHAT_VOICE_MESSAGES="1",
            SIMPLECHAT_VOICE_TRANSCRIPTION="1",
            SIMPLECHAT_TRANSCRIPTION_RPC_KEY=secrets.token_hex(32),
            SIMPLECHAT_TRANSCRIPTION_RESOLVE_RPC_KEY=secrets.token_hex(32),
            SIMPLECHAT_TRANSCRIPTION_FILES_RPC_KEY=secrets.token_hex(32),
        )
    if presence_probe:
        stack.command += ["-f", str(HERE / "presence-probe.yaml")]
    stack.storage_diagnostics = storage_diagnostics
    if storage_topology is not None:
        if not storage or stack.read_mode != "both" or stack.session_mode not in ("go", "split"):
            raise ValueError("Topology requires a storage workload, Chat Read and Session settings")
        stack.storage_topology = storage_topology
        stack.pg_owners = topology.instances(storage_topology)
    if storage_diagnostics and not (storage and inbox_diagnostics):
        raise ValueError("Storage diagnostics require a disposable diagnostic project")
    stack.session_diagnostics = bool(inbox_diagnostics and stack.session_mode and not storage)
    if inbox_diagnostics and stack.chat_workers != 1:
        raise ValueError("In-process diagnostics require a single Chat worker")
    if inbox_mode:
        stack.env["SIMPLECHAT_INBOX_SNAPSHOT"] = inbox_mode
    if inbox_diagnostics:
        stack.command += ["-f", str(HERE / "inbox-diagnostics.yaml")]
    if storage_diagnostics:
        stack.command += ["-f", str(HERE / "storage-diagnostics.yaml")]
    if group_calls:
        stack.command += ["-f", str(stack.backend / "livekit.compose.yaml")]
        stack.env.update(
            SIMPLECHAT_GROUP_CALLS="1",
            SIMPLECHAT_GROUP_VIDEO="1",
            SIMPLECHAT_WEB_PORT="19884",
            SIMPLECHAT_WEB_ORIGIN="https://localhost:19884",
            SIMPLECHAT_LIVEKIT_KEY=secrets.token_hex(12),
            SIMPLECHAT_LIVEKIT_SECRET=secrets.token_hex(32),
            SIMPLECHAT_SFU_SECRET=secrets.token_hex(32),
            SIMPLECHAT_SFU_PORT="19880",
            SIMPLECHAT_SFU_TCP_PORT="19881",
            SIMPLECHAT_SFU_UDP_PORT="19882",
            SIMPLECHAT_SFU_TURN_PORT="19883",
            SIMPLECHAT_LIVEKIT_URL="ws://127.0.0.1:19880",
        )
    if calls:
        stack.env["SIMPLECHAT_CALLS"] = "1"
    if typing:
        stack.env["SIMPLECHAT_TYPING"] = "1"
    if write_features:
        stack.command += ["-f", str(HERE / "chat-write-check.yaml")]
        stack.env.update(
            SIMPLECHAT_FORWARDING="1",
            SIMPLECHAT_VOICE_MESSAGES="1",
            SIMPLECHAT_SAVED_MESSAGES="1",
        )
    if fetch_wait_ms is not None:
        stack.env["SIMPLECHAT_KAFKA_FETCH_WAIT_MS"] = str(fetch_wait_ms)
    if not (setup and setup.preflight):
        print("Creating", stack.name, flush=True)
    async with AsyncExitStack() as lifetime:
        if offline_arm64:
            if not ((presence_probe or realtime_probe) and storage and guard_simplechat):
                raise ValueError("Offline images require a guarded WSS pilot")
            from presence_arm64 import offline_builds

            lifetime.enter_context(offline_builds(stack))
        if storage:
            import storage_guard

            if storage_record is not None:
                # The guard can stop a build or seed before this context yields.
                # Capture the safety metadata *after* project cleanup in that case too.
                lifetime.callback(lambda: storage_record.update(getattr(stack, "storage_meta", {})))
            if storage_topology is not None:
                lifetime.enter_context(topology.configured(stack, repeat=not guard_simplechat))
            await lifetime.enter_async_context(storage_guard.project(stack, guard_simplechat))
            if setup and setup.preflight:
                # The guard already observed the host. No up, down, seed or SSH tunnel.
                yield None, None, None, None, stack
                return
        else:
            lifetime.push_async_callback(stack.compose, "down", "--volumes", "--rmi", "local")
        extra = ["collector", "prometheus"] if ratio is not None else []
        if stack.backend == BACKEND or (stack.backend / "realtime-go").exists():
            extra.append("session")
        if stack.access_owner == "chat-read":
            extra.append("chat-read")
        if group_calls:
            extra.append("livekit")
        if media_pilot:
            await media_pilot.start(stack, ["web", *extra])
        elif setup:
            setup.stage("build")
            await stack.compose("build", "--with-dependencies", "web", *extra)
            setup.stage("startup")
            await stack.compose("up", "-d", "--wait", "--no-build", "web", *extra)
            if storage:
                await storage_guard.startup_times(stack)
            setup.stage("verify_routes")
        else:
            await stack.compose("up", "-d", "--wait", "--build", "web", *extra)
        if realtime_probe:
            stack.realtime_metadata = await stack.verify_realtime()
        if stack.backend == BACKEND or stack.reader_enabled:
            await stack.verify_readers()
            await stack.verify_read_image()
        if stack.writer_source is not None:
            await stack.verify_writer()
        if stack.session_mode:
            await session_metrics.verify(stack)
        if inbox_mode:
            await verify_inbox_mode(stack, inbox_mode)
        if stack.inbox_metadata:
            await stack.verify_inbox_image()
        if stack.notifications_metadata:
            await stack.verify_notifications_image()
        if stack.media_metadata:
            await stack.verify_media_image()
        if stack.profile_metadata:
            await stack.verify_profile()
        # Calls can explicitly build a checkout predating Go Presence.
        if presence_probe or stack.backend == BACKEND or (stack.backend / "presence-go").exists():
            stack.presence_metadata = await stack.verify_presence()
        certificate = await stack.compose(
            "exec", "-T", "web", "cat", "/data/caddy/pki/authorities/local/root.crt"
        )
        tls = ssl.create_default_context(cadata=certificate + "\n")
        endpoint = f"localhost:{await stack.port('web', 8443)}"
        if (realtime_browser or media_pilot) and "https://" + endpoint != stack.env[
            "SIMPLECHAT_WEB_ORIGIN"
        ]:
            raise RuntimeError("Unexpected browser test origin")
        async with AsyncExitStack() as stack_db:
            ports = {service: await stack.port(service, 5432) for service in stack.pg_owners}
            stack.databases = {}
            for owner in topology.OWNERS:
                conn = await asyncpg.connect(
                    host="127.0.0.1",
                    port=ports[topology.destination(storage_topology, owner)],
                    user="simplechat",
                    password=stack.env["LOAD_DB_PASSWORD"],
                    database=owner + "_db",
                )
                stack_db.push_async_callback(conn.close, timeout=5)
                stack.databases[owner] = conn
            identity = stack.databases["identity"]
            chat = stack.databases["chat"]
            if storage:
                await storage_guard.verify_containers(stack, chat)
            if await identity.fetchval("SELECT EXISTS(SELECT FROM accounts)"):
                raise RuntimeError("Expected an empty, disposable load database")
            data = None
            # Browser tests bootstrap the first administrator and register through the UI.
            if not realtime_browser and not (media_pilot and media_pilot.browser):
                print("Seeding isolated project", flush=True)
                data = await seed(identity, chat, setup=setup)
            yield chat, data, tls, endpoint, stack


async def seed(identity, db, *, setup=None):
    import seed_history

    if setup is not None:
        seed_history.initialize(setup)
    accounts = [uuid4() for _ in range(1000)]
    sessions = [uuid4() for _ in range(300)]
    tokens = [secrets.token_urlsafe(32) for _ in sessions]
    headers = [
        {
            "X-SimpleChat-Client": "ios",
            "Authorization": "Bearer " + token,
            "X-Session-Id": str(session),
        }
        for session, token in zip(sessions, tokens, strict=True)
    ]
    chats = [uuid4() for _ in range(250)]
    # Group, 50 active private conversations, then another 199 for account 200.
    participants = [list(range(200))] + [[i, i + 1] for i in range(200, 300, 2)]
    participants.extend([200, i] for i in range(300, 499))
    members = {(i, user): uuid4() for i, people in enumerate(participants) for user in people}

    async def create_sessions():
        await identity.executemany(
            """
          INSERT INTO sessions(id,account_id,client,device_name,created_at,last_user_activity_at,
            generation,access_hash,access_expires_at)
          VALUES($1,$2,'ios','Load',now(),now(),1,$3,now()+interval '30 minutes')
        """,
            [
                (sid, accounts[i], hashlib.sha256(tokens[i].encode()).digest())
                for i, sid in enumerate(sessions)
            ],
        )

    async with seed_history.phase(setup, identity, "seed_identity"), identity.transaction():
        await identity.executemany(
            """INSERT INTO accounts(id,login,created_at) VALUES($1,$2,now())""",
            [(uid, f"load{i:04}") for i, uid in enumerate(accounts)],
        )
        await identity.execute(
            "INSERT INTO profiles(account_id,username,display_name) SELECT id,login,login FROM accounts"
        )
        if setup is None:
            await create_sessions()
    async with seed_history.phase(setup, db, "seed_metadata"), db.transaction():
        # The recovery drill also seeds the last single-database schema,
        # before the chat directory started tracking Identity versions.
        statement = (
            "INSERT INTO chat_profiles(account_id,username,display_name,updated_at) VALUES ($1,$2,$2,now())"
            if identity is db
            else "INSERT INTO chat_profiles(account_id,username,display_name,updated_at,profile_version) VALUES ($1,$2,$2,now(),1)"
        )
        await db.executemany(
            statement + " ON CONFLICT (account_id) DO NOTHING",
            # Chat may also be importing the same profiles on startup.
            sorted((uid, f"load{i:04}") for i, uid in enumerate(accounts)),
        )
        await db.executemany(
            """
          INSERT INTO chats(id,kind,title,created_at,last_event_seq) VALUES($1,$2,$3,now(),$4)
        """,
            [
                (
                    chat,
                    "direct" if i else "group",
                    None if i else "Load",
                    100000 if not i else int(i > 50),
                )
                for i, chat in enumerate(chats)
            ],
        )
        await db.executemany(
            """
          INSERT INTO direct_chats(chat_id,first_account_id,second_account_id) VALUES($1,$2,$3)
        """,
            [
                (chats[i], *sorted(accounts[p] for p in participants[i]))
                for i in range(1, len(chats))
            ],
        )
        await db.executemany(
            """
          INSERT INTO memberships(id,chat_id,account_id,role,opened_at) VALUES($1,$2,$3,$4,now())
        """,
            [
                (mid, chats[i], accounts[p], "owner" if (i, p) == (0, 0) else "member")
                for (i, p), mid in members.items()
            ],
        )
        if setup is None:
            await db.execute(
                """
          INSERT INTO messages(id,chat_id,sender_id,client_message_id,submission_digest,kind,text,
                               created_seq,updated_seq,content_version,created_at)
          SELECT gen_random_uuid(),id,CASE WHEN kind='group' THEN $1::uuid ELSE $2::uuid END,
                 gen_random_uuid(),sha256(convert_to('fixture '||seq,'UTF8')),'text',
                 'Synthetic history '||seq,seq,seq,1,now()-(last_event_seq-seq)*interval '1 second'
          FROM chats CROSS JOIN LATERAL generate_series(1,last_event_seq) seq
        """,
                accounts[0],
                accounts[200],
            )
            await db.execute("""
          INSERT INTO chat_events(chat_id,seq,kind,entity_id,created_at)
          SELECT chat_id,created_seq,'message.created',id,created_at FROM messages
        """)
        else:
            # Keep all message timestamps relative to the metadata transaction,
            # including after a long pause between history batches.
            anchor = await db.fetchval("SELECT now()")
    if setup is not None:
        async with seed_history.phase(setup, db, "seed_history"):
            await seed_history.write(setup, db, chats, accounts, anchor)
    async with seed_history.phase(setup, db, "analyze"):
        await db.execute("ANALYZE")
    if setup is not None:
        # Preserve the 30-minute session lifetime for the generator.
        async with seed_history.phase(setup, identity, "seed_sessions"), identity.transaction():
            await create_sessions()
        async with seed_history.phase(setup, db, "verify_seed"):
            setup.data["verified"] = await seed_history.verify(identity, db, chats)
    return headers, [str(chat) for chat in chats], participants, members
