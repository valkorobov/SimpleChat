"""Compare Inbox modes and isolate Chat load in a disposable Compose project."""

import argparse
import asyncio
import json
import platform
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter as clock
from uuid import UUID

import admission
import host_guard
import httpx
import profile_metrics
import remote_load
import session_metrics
import topology
from client_metrics import Traffic, observe_pool, verify_window
from fixture import environment, verify_inbox_mode, writer_metadata
from probe_results import (
    correlate,
    diagnostics,
    difference,
    explain_writes,
    go_timings,
    probe_database,
)
from read_metrics import chat_usage, host_window, identity_usage, observers
from reads import directory, require, verify_directory
from run import Load, summary
from send_audit import reconcile, replay, wait_for_writers
from storage_analysis import storage_window
from topology_window import (
    checkpoints,
    notification_tail,
    wait_checkpoints,
    warmup_activity,
)
from window_metrics import Timeline

MODES = ("v1", "v2", "v2-preview")
CASES = (
    "lists",
    "private",
    "write",
    "list",
    "history",
    "search",
    "combined",
    "staggered",
)
CAPACITY = ("capacity_prime", "capacity", "capacity_recheck")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--modes", default="v1", help=", ".join(MODES))
    parser.add_argument(
        "--cases",
        default=",".join(CASES),
        help=", ".join(CASES) + ", single, capacity or profile alone",
    )
    parser.add_argument("--pairs", type=int, default=1)
    parser.add_argument("--seconds", type=int, default=15)
    parser.add_argument("--messages-per-second", help="Rates, e.g. 5,10,15,20 (default 20)")
    parser.add_argument(
        "--profile-background-pair",
        action="store_true",
        help="Prime the same Profile event in both direct Identity background measurements",
    )
    parser.add_argument(
        "--profile-stop-after-warmup",
        action="store_true",
        help="Stop only the background Profile in the isolated direct Identity read scenario",
    )
    parser.add_argument(
        "--recover",
        action="store_true",
        help="Replay unacknowledged sends after verification",
    )
    parser.add_argument(
        "--strict", action="store_true", help="Check send and read latency objectives"
    )
    parser.add_argument("--list-samples", type=int, default=40)
    parser.add_argument("--idle-seconds", type=int, default=0)
    parser.add_argument("--storage-settle-seconds", type=int, default=0)
    parser.add_argument(
        "--guard-simplechat",
        action="store_true",
        help="Check reference containers between windows",
    )
    parser.add_argument("--remote-generator", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--diagnostics", action="store_true")
    parser.add_argument("--storage", action="store_true", help="Storage control window")
    parser.add_argument("--storage-diagnostics", action="store_true")
    parser.add_argument("--storage-topology", choices=tuple(topology.BUDGETS))
    parser.add_argument(
        "--after-checkpoint",
        action="store_true",
        help="Wait for a natural checkpoint between two diagnostic rounds",
    )
    parser.add_argument("--storage-interval-ms", type=int, default=100, choices=(100, 200))
    parser.add_argument(
        "--publication",
        choices=("normal", "muted", "paused"),
        default="normal",
        help="Diagnostic control on the disposable Chat database only",
    )
    args = parser.parse_args(argv)
    for name, choices in (
        ("modes", MODES),
        ("cases", (*CASES, "single", "capacity", "profile")),
    ):
        selected = getattr(args, name).split(",")
        if len(set(selected)) != len(selected) or not set(selected) <= set(choices):
            parser.error(f"--{name}: expected unique comma-separated values from {choices}")
        setattr(args, name, selected)
    if "capacity" in args.cases and len(args.cases) > 1:
        parser.error("Use --cases capacity alone. It requires a different seed.")
    if "profile" in args.cases:
        if args.cases != ["profile"] or args.diagnostics or args.recover:
            parser.error("Use --cases profile alone, without write diagnostics or recovery")
        if args.messages_per_second not in (None, "8"):
            parser.error("Profile has a fixed rate of 8 reads/s. Omit --messages-per-second.")
        args.messages_per_second = "8"
    args.profile_background_pair |= args.profile_stop_after_warmup
    if args.profile_background_pair and (
        args.cases != ["profile"] or args.pairs != 1 or args.modes != ["v1"]
    ):
        parser.error("Background comparisons require a single v1 Profile round")
    if args.publication != "normal" and (args.strict or set(args.cases) - {"private", "write"}):
        parser.error("Publication controls are for private/write diagnosis only, not acceptance")
    requested_rates = "20" if args.messages_per_second is None else args.messages_per_second
    try:
        rates = [int(x) for x in requested_rates.split(",")]
    except ValueError:
        parser.error("Expected comma-separated integer rates")
    if len(set(rates)) != len(rates) or not all(1 <= r <= 20 for r in rates):
        parser.error("Use unique rates between 1 and 20 messages per second")
    args.messages_per_second = rates
    if not (1 <= args.seconds <= 300 and 1 <= args.list_samples <= 500 and 1 <= args.pairs <= 10):
        parser.error("Use 1–300 seconds, 1–500 list samples and 1–10 pairs")
    if not 0 <= args.idle_seconds <= 600:
        parser.error("Use 0–600 idle seconds")
    if args.remote_generator and (args.recover or {"capacity", "lists"} & set(args.cases)):
        parser.error("Use a local generator for recovery and list-only scenarios")
    args.storage |= args.storage_diagnostics
    if args.storage_topology and not args.storage:
        parser.error("--storage-topology requires --storage or --storage-diagnostics")
    if args.storage_settle_seconds and (
        not args.storage_topology or not 1 <= args.storage_settle_seconds <= 120
    ):
        parser.error("Use 1–120 settle seconds only for PostgreSQL topologies")
    if args.after_checkpoint and not (
        args.storage_topology
        and args.storage_diagnostics
        and args.pairs == 2
        and args.cases == ["write"]
        and len(rates) == 1
    ):
        parser.error(
            "--after-checkpoint requires two topology diagnostic rounds of write at one rate"
        )
    if args.storage and (
        args.storage_diagnostics != args.diagnostics
        or (args.remote_generator and not args.guard_simplechat)
        or not args.strict
        or args.recover
        or set(args.cases) - {"private", "write", "list", "combined", "profile"}
        or args.modes != ["v1"]
        or args.seconds > 60
        or max(rates) > 10
    ):
        parser.error(
            "Storage requires --strict, --guard-simplechat over SSH, normal v1 writes up to "
            "10/s for at most 60s and either --storage or --storage-diagnostics --diagnostics"
        )
    return args


def schedule(options):
    # Finish comparisons of unchanged responses before introducing any writers.
    for cases in (
        ["lists"] if "lists" in options.cases else [],
        [c for c in options.cases if c != "lists"],
    ):
        if not cases:
            continue
        for i in range(options.pairs):
            for mode in reversed(options.modes) if i % 2 else options.modes:
                yield i + 1, mode, cases


class DiagnosticLoad(Load):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.traffic = Traffic()
        self.list_failures = []
        self.remote_result = None

    async def api(self, user, path, **kwargs):
        delay = {"staggered.list": 0.125, "staggered.history": 0.375}.get(kwargs.get("label"))
        if delay:
            await asyncio.sleep(delay)
        return await super().api(user, path, **kwargs)

    async def samples(self, phase, second):
        if phase in ("combined", "staggered"):
            return await super().samples(phase, second)
        if phase == "list":
            data = await self.api(200, "/chats", label="write.list")
            if not data or len(data["items"]) != 200:
                self.errors["list_size"] += 1
        if phase == "history":
            page = await self.api(
                0, f"/chats/{self.chats[0]}/messages?limit=50", label="write.history"
            )
            if not page or len(page["items"]) != 50:
                self.errors["page_size"] += 1

    async def search(self, profiles, seconds):
        async def lookup(i):
            self.metrics["search_schedule"].append(max(0, clock() - begin - i / 4))
            name = f"load{i % len(profiles):04}"
            row = await self.api(
                20 + i % 280, "/profiles/by-username/@" + name.upper(), label="search"
            )
            if row != profile_metrics.expected(profiles, name):
                self.errors["wrong_profile"] += 1

        begin = clock()
        async with asyncio.TaskGroup() as jobs:
            for i in range(4 * seconds):
                await asyncio.sleep(max(0, begin + i / 4 - clock()))
                jobs.create_task(lookup(i))

    async def writes(self, case, seconds, profiles, rate=20, *, strict=False, on_responses=None):
        self.traffic.begin = clock()
        if case == "profile":
            await profile_metrics.reads(self, profiles, seconds)
            return
        async with asyncio.TaskGroup() as jobs:
            jobs.create_task(
                self.phase(
                    case,
                    rate,
                    seconds,
                    private_only=case in ("private", "single"),
                    retry_at=min(1, rate - 1),
                    pad=on_responses is None,
                )
            )
            if case in ("search", "combined", "staggered"):
                jobs.create_task(self.search(profiles, seconds))
        if on_responses:
            # Signal completion as soon as the last request returns, even
            # if the load generator still owes a fraction of a second.
            on_responses()
            await asyncio.sleep(max(0, self.traffic.begin + seconds - clock()))
            self.metrics[case + ".elapsed"][-1] = clock() - self.traffic.begin
        if len(self.accepted) != rate * seconds:
            self.errors["incomplete_workload"] += 1
        verify_window(self, case, seconds, rate, strict)

    def result(self):
        if self.remote_result is not None:
            return self.remote_result | {"errors": dict(self.errors)}
        return {
            "accepted": len(self.accepted),
            **({"list_failures": self.list_failures} if self.list_failures else {}),
            "retries": self.retries,
            "client": self.traffic.report(self.sends),
            "http": dict(self.statuses),
            "operations": dict(self.operations),
            "errors": dict(self.errors),
            "milliseconds": {k.split(".")[-1]: summary(v) for k, v in self.metrics.items()},
            "bytes": {k.split(".")[-1]: summary(v, 1) for k, v in self.sizes.items()},
        }


def check_snapshot(result, errors):
    inbox = result["server"]["inbox"]
    if "invalid_snapshot" in inbox:
        errors["unexpected_fallback"] += inbox["invalid_snapshot"]["n"]
    if result["case"] == "warm":
        reads = result["operations"].get("list", {}).get(200, 0)
        for key in ("count_hits", "preview_hits"):
            expected = reads * 200 if key == "count_hits" or result["mode"] == "v2-preview" else 0
            if inbox.get(key, {}).get("sum", 0) != expected:
                errors[key] += 1


async def outbox(db):
    row = await db.fetchrow("""
        SELECT count(*) AS pending,
          coalesce(extract(epoch from now()-min(created_at)),0)::float AS oldest_seconds
        FROM service_outbox
    """)
    return dict(row)


@asynccontextmanager
async def publication(db, mode):
    if mode != "paused":
        yield
        return
    # Same key as transport.publish_batch, but held by the fixture connection.
    # Other sessions keep writing the real outbox. Release before reconciliation.
    key = "hashtextextended('sc_chat', 70156)"
    async with asyncio.timeout(10):
        await db.execute(f"SELECT pg_advisory_lock({key})")
    try:
        yield
    finally:
        await db.execute(f"SELECT pg_advisory_unlock({key})")


async def received(stack):
    return await stack.databases["notifications"].fetchval(
        "SELECT count(*) FROM service_inbox WHERE consumer='notifications.v1'"
    )


async def settle(stack, target, result=None):
    # Avoid a Kafka CLI/JVM startup between windows. Wait for Chat and the
    # heaviest consumer first. Verify every consumer via stack.drain() at end.
    start = clock()
    while True:
        pending = await outbox(stack.databases["chat"])
        count = await received(stack)
        if not pending["pending"] and count >= target:
            return {"seconds": round(clock() - start, 3), "notifications": count}
        # This is cooldown between *finished* windows. Allow the same drain
        # budget as the final queue check, without extending any request.
        if clock() - start >= 240:
            if result is not None:
                result["outbox_at_failure"] = pending
                result["notifications_pending"] = max(0, target - count)
            raise RuntimeError(
                f"Cooldown failed: outbox={pending['pending']}, notifications={count}/{target}"
            )
        await asyncio.sleep(0.5)


def host():
    try:
        cpu = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
        khz = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
        return sum(cpu), cpu[3] + cpu[4], int(khz.read_text()) if khz.exists() else None
    except (OSError, ValueError, IndexError):
        return None


@asynccontextmanager
async def window(stack, snapshot, result, detailed, traffic):
    db = stack.databases["chat"]

    async def queues():
        return {
            "outbox": await outbox(db),
            "notifications": await received(stack) - result["settle"]["notifications"],
        }

    if detailed or "storage" in result:
        await asyncio.sleep(1.1)  # exclude warmup counters and the preceding window
    if detailed:
        traffic.diagnostics = True
        counters = await diagnostics(stack)
    result["outbox_start"] = await outbox(db)
    before, _ = await snapshot()
    start = host()
    timeline = Timeline(
        snapshot,
        before,
        sample_memory=bool(stack.storage_topology and stack.profile_owner),
    )
    try:
        async with (
            host_window() as metrics,
            host_guard.connections(stack, result),
            probe_database(stack, result)
            if detailed and "storage" not in result
            else nullcontext(),
            timeline.during(result, queues, detailed=detailed),
        ):
            yield timeline
    finally:
        end = host()
        after, memory = await snapshot()
        if start and end and end[0] > start[0]:
            metrics.update(
                cpu_busy_pct=round(100 * (1 - (end[1] - start[1]) / (end[0] - start[0])), 2),
                cpu0_khz=[start[2], end[2]],
            )
        result.update(
            **timeline.elapsed(after),
            memory=memory,
            host=metrics,
            outbox_end=await outbox(db),
        )
        if detailed:
            await asyncio.sleep(1.2)  # allow the server's one-second metrics flush
            after, go = await asyncio.gather(diagnostics(stack), go_timings(stack))
            result["server"] = difference(counters, after, traffic.traces)
            result["requests_us"] = correlate(traffic, after | go)


async def finish_writes(stack, load, result, timeline, recover, probe=None):
    db = stack.databases["chat"]
    if any(not isinstance(s.status, int) for s in load.sends):
        await wait_for_writers(db)
    if probe:
        await probe.snapshot("audit")
    audit, found = await reconcile(load, db)
    result["send_audit"] = audit
    before = result["settle"]["notifications"]
    target = before + audit["pushes"]
    result["notifications_pending"] = max(0, target - await received(stack))
    if probe:
        await probe.snapshot("drain")
    result["drain"] = await settle(stack, target, result)
    result["until_drained"] = await timeline.sample()
    if result["drain"]["notifications"] != target:
        load.errors["wrong_notification_count"] += 1
    if recover and any(not s.ack for s in load.sends):
        result["recovery"] = await replay(load, db, found)
        target = before + result["recovery"]["database"]["pushes"]
        if (await settle(stack, target, result))["notifications"] != target:
            load.errors["wrong_recovered_notification_count"] += 1
    return target


def save(report, output):
    if "storage_meta" in report and report.get("generator") == "ssh":
        # Return the in-memory report over the private pipe after cleanup. Writing
        # the growing trace on the Pi would itself compete with PostgreSQL.
        return
    output.write_text(json.dumps(report, indent=2) + "\n")


def check_warmup(report, warmup, pair, mode, case):
    if warmup.errors:
        report["warmup_failure"] = {
            "round": pair,
            "mode": mode,
            "case": case,
            "operations": dict(warmup.operations),
            "errors": dict(warmup.errors),
        }
        data = getattr(warmup, "remote_result", None) or {}
        if failures := data.get("list_failures") or getattr(warmup, "list_failures", None):
            report["warmup_failure"]["list_failures"] = failures
        raise RuntimeError(f"Warmup failed: {dict(warmup.errors)}")


async def switch(stack, mode, recreate):
    if recreate:
        stack.env["SIMPLECHAT_INBOX_SNAPSHOT"] = mode
        await stack.compose("up", "-d", "--wait", "--no-deps", "--force-recreate", "inbox")
    await verify_inbox_mode(stack, mode)
    # Only the disposable project returned by fixture.environment is touched.
    await stack.databases["inbox"].execute("TRUNCATE inbox_counts")


async def extend_sessions(stack):
    # A matrix can outlive the 30-minute test access tokens. The isolated fixture
    # has only synthetic users. Never replace or extend credentials in a real app.
    await stack.databases["identity"].execute(
        "UPDATE sessions SET access_expires_at = now() + interval '30 minutes'"
    )


async def prepare_mixed(db):
    # The fixture already gives user 2 one group. Add an empty direct and Saved.
    await db.execute("""
        WITH owner AS (SELECT account_id AS id FROM chat_profiles WHERE username='load0002'),
             peer AS (SELECT account_id AS id FROM chat_profiles WHERE username='load0999'),
             rooms AS (
                 INSERT INTO chats(id, kind, created_at, saved_owner_id)
                 SELECT gen_random_uuid(), 'direct', now(), NULL::uuid
                 UNION ALL SELECT gen_random_uuid(), 'saved', now(), id FROM owner
                 RETURNING id, kind
             ), pair AS (
                 INSERT INTO direct_chats(chat_id, first_account_id, second_account_id)
                 SELECT rooms.id, least(owner.id, peer.id), greatest(owner.id, peer.id)
                 FROM rooms, owner, peer WHERE rooms.kind='direct'
             )
        INSERT INTO memberships(id, chat_id, account_id, opened_at)
        SELECT gen_random_uuid(), rooms.id, owner.id, now() FROM rooms, owner
        UNION ALL SELECT gen_random_uuid(), rooms.id, peer.id, now()
             FROM rooms, peer WHERE rooms.kind='direct'
    """)


async def prepare_capacity(db):
    # 22 accounts, each with the original group and 200 additional dialogs.
    # Each returned direct preview occupies a distinct in-memory entry.
    await db.execute("""
        WITH pairs AS MATERIALIZED (
            SELECT gen_random_uuid() AS id, a.account_id AS me, b.account_id AS peer
            FROM chat_profiles a CROSS JOIN chat_profiles b
            WHERE a.username BETWEEN 'load0000' AND 'load0021'
              AND b.username BETWEEN 'load0500' AND 'load0699'
        ), rooms AS (
            INSERT INTO chats(id, kind, created_at, last_event_seq)
            SELECT id, 'direct', now(), 1 FROM pairs
        ), direct AS (
            INSERT INTO direct_chats(chat_id, first_account_id, second_account_id)
            SELECT id, least(me,peer), greatest(me,peer) FROM pairs
        ), members AS (
            INSERT INTO memberships(id, chat_id, account_id, opened_at)
            SELECT gen_random_uuid(), id, me, now() FROM pairs
            UNION ALL SELECT gen_random_uuid(), id, peer, now() FROM pairs
        ), history AS (
            INSERT INTO messages(id, chat_id, sender_id, client_message_id,
                     submission_digest, kind, text, created_seq, updated_seq, content_version, created_at)
            SELECT gen_random_uuid(), id, peer, gen_random_uuid(),
                     sha256('test'::bytea), 'text', repeat('Тест ', 40), 1, 1, 1, now()
            FROM pairs
            RETURNING id, chat_id
        )
        INSERT INTO chat_events(chat_id, seq, kind, entity_id)
        SELECT chat_id, 1, 'message.created', id FROM history
    """)
    await db.execute("ANALYZE")


async def capacity(load, case, reference):
    users = {
        "capacity_prime": [0] * 5,
        "capacity": range(1, 22),
        "capacity_recheck": [21, 0],
    }
    for user in users[case]:
        page = await load.api(user, "/chats", label=case + ".list")
        if not page:
            continue
        rows = page["items"]
        if (
            len(rows) != 201
            or sum(row["kind"] == "direct" and row["last_message"] is not None for row in rows)
            != 200
        ):
            load.errors["missing_preview"] += 1
        if page != reference.setdefault(user, page):
            load.errors["list_mismatch"] += 1


async def advance(db, ids):
    # Synthetic message + journal row, exactly like fixture.seed. No HTTP load
    # or notification fan-out is included in the cost of the following read.
    await db.execute(
        """
        WITH changed AS (
            UPDATE chats SET last_event_seq=last_event_seq+1 WHERE id=ANY($1::uuid[])
            RETURNING id, last_event_seq
        ), created AS (
            INSERT INTO messages(id, chat_id, sender_id, client_message_id,
                     submission_digest, kind, text, created_seq, updated_seq, content_version, created_at)
            SELECT gen_random_uuid(), id, account_id, gen_random_uuid(),
                     sha256('test'::bytea), 'text', 'List probe', last_event_seq, last_event_seq, 1, now()
            FROM changed, chat_profiles WHERE username='load0200'
            RETURNING id, chat_id, created_seq
        )
        INSERT INTO chat_events(chat_id, seq, kind, entity_id)
        SELECT chat_id, created_seq, 'message.created', id FROM created
    """,
        ids,
    )


async def restore_lists(db, ids):
    # Reuse the same 200 baseline dialogs across modes, before any HTTP writes.
    await db.execute(
        """
        WITH removed AS (
            DELETE FROM messages WHERE chat_id=ANY($1::uuid[]) AND text='List probe'
            RETURNING id, chat_id
        ), events AS (
            DELETE FROM chat_events WHERE entity_id IN (SELECT id FROM removed)
        )
        UPDATE chats c SET last_event_seq=last_event_seq-n
        FROM (SELECT chat_id, count(*) AS n FROM removed GROUP BY chat_id) r
        WHERE c.id=r.chat_id
    """,
        ids,
    )


async def read_lists(load, case, samples, reference):
    user, expected = {"backlog": (1, 1), "mixed": (2, 3)}.get(case, (200, 200))
    path = "/chats?include_saved=true" if case == "mixed" else "/chats"
    for _ in range(samples):
        page = await load.api(user, path, label=case + ".list")
        if not page:
            continue
        rows = page["items"]
        if len(rows) != expected:
            load.errors["list_size"] += 1
        elif case == "backlog" and rows[0]["unread_count"] != 100_000:
            load.errors["backlog"] += 1
        elif case == "mixed" and {r["kind"] for r in rows} != {
            "saved",
            "direct",
            "group",
        }:
            load.errors["kinds"] += 1
        if case in ("one_changed", "all_changed"):
            changed = sum(
                (r["last_message"] or {}).get("text") == "List probe"
                and r["last_message"]["created_seq"] == r["last_event_seq"]
                for r in rows
            )
            if changed != (1 if case == "one_changed" else 200):
                load.errors["stale_preview"] += 1
        elif page != reference.setdefault("warm" if case == "cold" else case, page):
            load.errors["list_mismatch"] += 1


async def measure(options, report):
    async with (
        remote_load.coordinator_guard()
        if options.remote_generator and options.storage
        else nullcontext(),
        environment(
            None,
            inbox_mode=options.modes[0],
            inbox_diagnostics=options.diagnostics,
            storage=options.storage,
            guard_simplechat=options.guard_simplechat,
            storage_diagnostics=options.storage_diagnostics,
            storage_topology=options.storage_topology,
        ) as (
            db,
            data,
            tls,
            endpoint,
            stack,
        ),
        httpx.AsyncClient(
            base_url="https://" + endpoint, verify=tls, timeout=30, trust_env=False
        ) as http,
    ):
        if options.storage:
            reference_state = stack.reference_state
            report["storage_meta"] = stack.storage_meta
            if options.storage_topology:
                report["storage_topology"] = options.storage_topology
                report["storage_settle_seconds"] = options.storage_settle_seconds
                if options.storage_settle_seconds:
                    await asyncio.sleep(options.storage_settle_seconds)
            require(
                stack.send_concurrency == 4
                and stack.chat_workers == 1
                and stack.read_mode == "both"
                and stack.session_mode in ("split", "go")
                and stack.session_workload == "standard",
                "Unexpected storage profile",
            )
        else:
            reference_state = await host_guard.state(stack) if options.guard_simplechat else None
        report["chat_read"] = stack.read_mode
        report.update(stack.profile_metadata)
        report.update(stack.inbox_metadata)
        report.update(stack.notifications_metadata)
        if stack.presence_metadata:
            report.update(
                presence_impl=stack.presence_metadata["impl"],
                presence_image=stack.presence_metadata["image"],
                presence_sha256=stack.presence_metadata["source_sha256"],
            )
        report.update(writer_metadata(stack))
        report.update(stack.session_metadata)
        if stack.read_mode != "off":
            report["chat_read_impl"] = stack.read_impl
            report["chat_read_sha256"] = stack.reader_source
        report["generator"] = "ssh" if options.remote_generator else "local"
        report["backend_sha256"] = stack.source
        report["chat_send_concurrency"] = stack.send_concurrency
        report["chat_workers"] = stack.chat_workers
        activity = stack.session_workload == "activity"
        if activity:
            await session_metrics.activity_fixture(stack, http, data[0])
        profiles = {}
        if set(options.cases) & {"search", "combined", "staggered", "profile"}:
            profiles = await directory(stack, http, data[0])
        if options.cases == ["profile"] or (stack.profile_owner and profiles):
            require(
                stack.profile_owner and stack.session_mode,
                "Set LOAD_PROFILE_OWNER and LOAD_SESSION",
            )
            await profile_metrics.warmup(
                stack,
                http,
                data[0],
                profiles,
                report,
                background=options.profile_background_pair,
                stop=options.profile_stop_after_warmup,
            )
        await extend_sessions(stack)
        if options.remote_generator:
            report["latency_401_ms"] = await remote_load.initialize(stack, endpoint, data, profiles)
        else:
            report["latency_401_ms"] = await remote_load.latency(http)
        trigger = await db.fetchval("SELECT current_setting('simplechat.service', true)")
        require(trigger != "chat", "The seed connection must bypass message fan-out")
        if options.diagnostics and not options.storage:
            report["postgres_insert"] = await explain_writes(db)
        if options.publication == "muted":
            await db.execute("UPDATE memberships SET muted=true")
        if "lists" in options.cases:
            await prepare_mixed(db)
        if "capacity" in options.cases:
            await prepare_capacity(db)
        reference = {}
        ids = [UUID(data[1][1]), *(UUID(v) for v in data[1][51:])]
        # Notifications deduplicates identity.events.v1, including the single
        # profile event used to prime both sides of the background comparison.
        target = int(options.profile_background_pair)
        for pair, mode, cases in schedule(options):
            if options.after_checkpoint and pair == 2:
                # Require a completion after the first window has fully drained.
                baseline = await checkpoints(stack)
                report["checkpoint_wait"] = await wait_checkpoints(stack, baseline)
            print(f"Round {pair}, {mode}: {', '.join(cases)}", flush=True)
            # Storage rounds repeat v1 on the same warm project, including Inbox.
            await switch(stack, mode, bool(report["runs"]) and not options.storage)
            await extend_sessions(stack)
            roles = (*stack.pool_limits, "inbox", "identity")
            if stack.session_mode == "go":
                roles += ("session",)
            async with (
                host_guard.observe_databases(stack),
                observers(stack, memory_roles=roles) as snapshot,
            ):

                async def run(case, reads=None, *, pair=pair, mode=mode, rate=None):
                    nonlocal target
                    load = DiagnosticLoad(http, data, tls, endpoint)
                    result = {
                        "round": pair,
                        "mode": mode,
                        "case": case,
                        "complete": False,
                    }
                    if rate is not None:
                        result.update(rate=rate, scheduled=options.seconds * rate)
                    report["runs"].append(result)
                    save(report, options.output)
                    try:
                        result["settle"] = await settle(stack, target, result)
                        counters = await admission.capture(stack)
                        if stack.session_mode:
                            session_before = await session_metrics.counters(stack)
                        if activity:
                            marker = await session_metrics.reset_activity(stack, data[0])
                        async with (
                            notification_tail(stack, result)
                            if case != "profile"
                            else nullcontext() as tail,
                            storage_window(options, stack, result, load) as probe,
                        ):
                            async with (
                                host_guard.protect(
                                    stack, None if options.storage else reference_state
                                ),
                                publication(db, options.publication),
                                window(
                                    stack,
                                    snapshot,
                                    result,
                                    options.diagnostics,
                                    load.traffic,
                                ) as timeline,
                            ):
                                if probe:
                                    await probe.snapshot("offer")
                                if case in CAPACITY:
                                    await capacity(load, case, reference)
                                elif reads is not None:
                                    await read_lists(load, case, reads, reference)
                                elif options.remote_generator:
                                    generator = await remote_load.generate(
                                        load,
                                        case,
                                        options.seconds,
                                        rate,
                                        options.strict,
                                        on_responses=tail.start if tail else None,
                                    )
                                else:
                                    await load.writes(
                                        case,
                                        options.seconds,
                                        profiles,
                                        rate,
                                        strict=options.strict,
                                        on_responses=tail.start if tail else None,
                                    )
                                if probe:
                                    await probe.snapshot("responses")
                            if case == "profile":
                                timings = load.result()["client"]["milliseconds_by_status"]
                                result["profile_reads"] = sum(
                                    timings.get(op, {}).get("n", 0)
                                    for op in ("me 200", "search 200")
                                )
                                if result["profile_reads"] != result["scheduled"]:
                                    load.errors["incomplete_profile_reads"] += 1
                                if probe:
                                    await probe.snapshot("audit")
                                    await probe.snapshot("drain")
                                result["drain"] = await settle(stack, target, result)
                                result["until_drained"] = await timeline.sample()
                            elif "scheduled" in result:
                                target = await finish_writes(
                                    stack,
                                    load,
                                    result,
                                    timeline,
                                    options.recover,
                                    probe,
                                )
                                if tail:
                                    await tail.finish(target)
                        if tail and options.remote_generator:
                            tail.adjust_clock(result["storage"]["clock"])
                        gate = result["admission"] = admission.measurement(
                            counters, await admission.capture(stack)
                        )
                        if not options.recover and "scheduled" in result:
                            actual = load.result()["operations"]
                            attempted = sum(
                                sum(actual.get(op, {}).values()) for op in ("send", "retry")
                            )
                            if gate["admitted"] + gate["rejected"] != attempted:
                                load.errors["admission_count_mismatch"] += 1
                        if options.remote_generator:
                            for boundary in (
                                result,
                                *result["offered"],
                                result["until_drained"],
                            ):
                                cpu = boundary["cpu"]
                                cpu["coordinator_seconds"] = cpu.pop("generator_seconds")
                            result["cpu"]["generator_seconds"] = generator
                        result["chat_total"] = chat_usage(result)
                        result["identity_total"] = identity_usage(result)
                        if stack.session_mode:
                            result["session_rpc"] = session_metrics.delta(
                                session_before, await session_metrics.counters(stack)
                            )
                            if "scheduled" in result and not options.recover:
                                session_metrics.check_profile_routing(
                                    stack,
                                    result["session_rpc"],
                                    load.result()["operations"],
                                )
                            if activity:
                                await session_metrics.audit_activity(
                                    stack,
                                    data[0],
                                    marker,
                                    load.sends,
                                    result,
                                    load.errors,
                                )
                        await host_guard.check(stack, reference_state, result)
                        if reads is not None and not load.errors:
                            cpu = result["cpu"]
                            cpu["seconds_per_1000_reads"] = {
                                name: round(1000 * value / reads, 4)
                                for name, value in (
                                    cpu["seconds"] | {"stack": cpu["stack_seconds"]}
                                ).items()
                            }
                        result["complete"] = True
                    except Exception as exc:
                        result["exception_type"] = type(exc).__name__
                        raise
                    finally:
                        result.update(load.result())
                        if "server" in result:
                            check_snapshot(result, load.errors)
                            result["errors"] = dict(load.errors)
                        save(report, options.output)
                        print(
                            case,
                            "accepted",
                            result["accepted"],
                            "http",
                            result["operations"],
                            "errors",
                            result["errors"],
                            "p95 ms",
                            {name: row.get("p95") for name, row in result["milliseconds"].items()},
                            flush=True,
                        )
                    if options.storage and set(result["errors"]) - {
                        "slow_send",
                        "slow_history",
                        "slow_list",
                    }:
                        raise RuntimeError("Storage window failed integrity checks")

                if cases == ["capacity"]:
                    for case in CAPACITY:
                        await run(case)
                elif cases == ["lists"]:
                    await run("cold", 1)
                    for case in ("warm", "backlog", "mixed"):
                        warmup = DiagnosticLoad(http, data, tls, endpoint)
                        await read_lists(warmup, case, 5, reference)
                        check_warmup(report, warmup, pair, mode, case)
                        await run(case, options.list_samples)
                    await advance(db, ids[:1])
                    await run("one_changed", 1)
                    await advance(db, ids)
                    await run("all_changed", 1)
                    await restore_lists(db, ids)
                else:
                    await settle(stack, target)
                    warmup = DiagnosticLoad(http, data, tls, endpoint)
                    if options.remote_generator:
                        async with (
                            warmup_activity(stack, report)
                            if options.storage_settle_seconds
                            else nullcontext()
                        ):
                            warmup.remote_result = await remote_load.request("warmup", None)
                        warmup.errors.update(warmup.remote_result["errors"])
                        warmup.operations = warmup.remote_result["operations"]
                    else:
                        await warmup.samples("combined", 1)
                    check_warmup(report, warmup, pair, mode, "combined")
                    report.setdefault("warmup", []).append(warmup.result())
                    if options.storage:
                        # The pre-warmup pause protects the first cold query from
                        # autovacuum. Profile needs its own pause after warmup,
                        # including any Kafka probe and stop in the paired runs.
                        delay = 10
                        if stack.profile_owner and options.idle_seconds:
                            delay = max(delay, options.storage_settle_seconds)
                            report["profile_post_warmup_seconds"] = delay
                        await asyncio.sleep(delay)
                    if options.idle_seconds and "idle" not in report:
                        idle = report["idle"] = {"settle": await settle(stack, target)}
                        async with (
                            host_guard.protect(stack, reference_state),
                            window(stack, snapshot, idle, False, warmup.traffic) as timeline,
                        ):
                            await timeline.idle(options.idle_seconds)
                        idle["cpu"]["coordinator_seconds"] = idle["cpu"].pop("generator_seconds")
                        idle["chat_total"] = chat_usage(idle)
                        idle["identity_total"] = identity_usage(idle)
                        await host_guard.check(stack, reference_state, idle)
                        save(report, options.output)
                    for case in cases:
                        for rate in options.messages_per_second:
                            await extend_sessions(stack)
                            await run(case, rate=rate)
        if options.profile_stop_after_warmup:
            await profile_metrics.restore(stack, http, data[0], profiles, report)
            target += 1  # Additional profile change for the recovery check.
        if activity:
            report["session_denials"] = await session_metrics.check_revocation(stack, http, data[0])
        if set(options.cases) - {"lists", "capacity"}:
            async with asyncio.timeout(240):
                report["queues"] = await stack.drain()
            report["written"] = await db.fetchval("SELECT count(*) FROM messages") - 100_199
            require(
                report["queues"]["inbox"] == target,
                "Notification count changed after drain",
            )
            if options.profile_background_pair:
                report["profile_directory_rows_after_drain"] = len(await verify_directory(stack))
    report["complete"] = True


def main():
    options = parse_args()
    report = {
        "complete": False,
        "started_utc": datetime.now(UTC).isoformat(),
        "host": platform.platform(),
        "modes": options.modes,
        "cases": options.cases,
        "rounds": options.pairs,
        "seconds": options.seconds,
        "messages_per_second": options.messages_per_second,
        "recover": options.recover,
        "strict": options.strict,
        "list_samples": options.list_samples,
        "diagnostics": options.diagnostics,
        "publication": options.publication,
        "runs": [],
    }
    try:
        with observe_pool():
            asyncio.run(measure(options, report))
    except (Exception, KeyboardInterrupt, asyncio.CancelledError) as error:
        # A failed startup or teardown can occur outside any measured window.
        # Never copy raw subprocess or HTTP exception text to the report.
        report["complete"] = False
        report["exception_type"] = type(error).__name__
        raise
    finally:
        report["finished_utc"] = datetime.now(UTC).isoformat()
        report["accepted"] = sum(r.get("accepted", 0) for r in report["runs"])
        report["passed"] = (
            report["complete"]
            and all(r["complete"] and not r["errors"] for r in report["runs"])
            and report["accepted"] == report.get("written", 0)
        )
        save(report, options.output)
        if options.remote_generator:
            print(remote_load.PREFIX + json.dumps(["report", report]), flush=True)
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
