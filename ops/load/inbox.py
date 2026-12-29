"""Compare Inbox modes and isolate Chat load in a disposable Compose project."""

import argparse
import asyncio
import json
import platform
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter as clock
from uuid import UUID

import httpx
from fixture import environment, verify_inbox_mode
from read_metrics import cpu_metrics, host_window, observers
from reads import directory, require
from run import Load, summary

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
        "--cases", default=",".join(CASES), help=", ".join(CASES) + " or capacity alone"
    )
    parser.add_argument("--pairs", type=int, default=1)
    parser.add_argument("--seconds", type=int, default=15)
    parser.add_argument("--list-samples", type=int, default=40)
    parser.add_argument("--diagnostics", action="store_true")
    args = parser.parse_args(argv)
    for name, choices in (("modes", MODES), ("cases", (*CASES, "capacity"))):
        selected = getattr(args, name).split(",")
        if len(set(selected)) != len(selected) or not set(selected) <= set(choices):
            parser.error(f"--{name}: expected unique comma-separated values from {choices}")
        setattr(args, name, selected)
    if "capacity" in args.cases and len(args.cases) > 1:
        parser.error("Use --cases capacity alone. It requires a different seed.")
    if not (1 <= args.seconds <= 60 and 1 <= args.list_samples <= 500 and 1 <= args.pairs <= 10):
        parser.error("Use 1–60 seconds, 1–500 list samples and 1–10 pairs")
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
    expected_pushes = 0

    async def api(self, user, path, **kwargs):
        delay = {"staggered.list": 0.125, "staggered.history": 0.375}.get(kwargs.get("label"))
        if delay:
            await asyncio.sleep(delay)
        row = await super().api(user, path, **kwargs)
        if row and kwargs.get("expected") == 201:
            self.expected_pushes += 199 if path == f"/chats/{self.chats[0]}/messages" else 1
        return row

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
        begin = clock()
        for i in range(4 * seconds):
            await asyncio.sleep(max(0, begin + i / 4 - clock()))
            name = f"load{i:04}"
            row = await self.api(20 + i, "/profiles/by-username/@" + name.upper(), label="search")
            if row and (row["username"] != name or row["account_id"] != profiles[name]):
                self.errors["wrong_profile"] += 1

    async def writes(self, case, seconds, profiles):
        async with asyncio.TaskGroup() as jobs:
            jobs.create_task(self.phase(case, 20, seconds, private_only=case == "private"))
            if case in ("search", "combined", "staggered"):
                jobs.create_task(self.search(profiles, seconds))
        if len(self.accepted) != 20 * seconds:
            self.errors["incomplete_workload"] += 1

    def result(self):
        return {
            "accepted": len(self.accepted),
            "retries": self.retries,
            "http": dict(self.statuses),
            "operations": dict(self.operations),
            "errors": dict(self.errors),
            "milliseconds": {k.split(".")[-1]: summary(v) for k, v in self.metrics.items()},
            "bytes": {k.split(".")[-1]: summary(v, 1) for k, v in self.sizes.items()},
        }


async def diagnostics(stack):
    async def read(role):
        raw = await stack.compose("exec", "-T", role, "cat", "/tmp/inbox-metrics.json")
        return role, json.loads(raw)

    return dict(await asyncio.gather(read("chat"), read("inbox")))


def difference(before, after):
    result = {}
    for role, values in after.items():
        result[role] = {}
        for key, (count, total, peak) in values.items():
            n, s, _ = before[role].get(key, [0, 0, 0])
            if count > n:
                result[role][key] = {
                    "n": count - n,
                    "sum": round(total - s, 7),
                    "max_since_start": peak,
                }
            elif count < n:
                raise RuntimeError("Server counters were reset")
    return result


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
async def window(stack, snapshot, result, detailed):
    db = stack.databases["chat"]
    if detailed:
        await asyncio.sleep(1.1)  # exclude warmup counters and the preceding window
        counters = await diagnostics(stack)
    result["outbox_start"] = await outbox(db)
    before, _ = await snapshot()
    start = host()
    begin = clock()
    try:
        async with host_window() as metrics:
            yield
    finally:
        end = host()
        elapsed = clock() - begin
        after, memory = await snapshot()
        cpu = cpu_metrics(before, after, 0)
        del cpu["seconds_per_gib"]
        if start and end and end[0] > start[0]:
            metrics.update(
                cpu_busy_pct=round(100 * (1 - (end[1] - start[1]) / (end[0] - start[0])), 2),
                cpu0_khz=[start[2], end[2]],
            )
        result.update(
            seconds=round(elapsed, 3),
            cpu=cpu,
            memory=memory,
            host=metrics,
            outbox_end=await outbox(db),
        )
        if detailed:
            await asyncio.sleep(1.2)  # allow the server's one-second metrics flush
            result["server"] = difference(counters, await diagnostics(stack))


def save(report, output):
    output.write_text(json.dumps(report, indent=2) + "\n")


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
        environment(None, inbox_mode=options.modes[0], inbox_diagnostics=options.diagnostics) as (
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
        report["backend_sha256"] = stack.source
        profiles = {}
        if set(options.cases) & {"search", "combined", "staggered"}:
            profiles = await directory(stack, http, data[0])
        trigger = await db.fetchval("SELECT current_setting('simplechat.service', true)")
        require(trigger != "chat", "The seed connection must bypass message fan-out")
        if "lists" in options.cases:
            await prepare_mixed(db)
        if "capacity" in options.cases:
            await prepare_capacity(db)
        reference = {}
        ids = [UUID(data[1][1]), *(UUID(v) for v in data[1][51:])]
        target = 0
        for pair, mode, cases in schedule(options):
            print(f"Round {pair}, {mode}: {', '.join(cases)}", flush=True)
            await switch(stack, mode, bool(report["runs"]))
            await extend_sessions(stack)
            async with observers(stack, memory_roles=("chat", "inbox")) as snapshot:

                async def run(case, reads=None, *, pair=pair, mode=mode):
                    nonlocal target
                    load = DiagnosticLoad(http, data, tls, endpoint)
                    result = {
                        "round": pair,
                        "mode": mode,
                        "case": case,
                        "complete": False,
                    }
                    report["runs"].append(result)
                    save(report, options.output)
                    try:
                        result["settle"] = await settle(stack, target, result)
                        async with window(stack, snapshot, result, options.diagnostics):
                            if case in CAPACITY:
                                await capacity(load, case, reference)
                            elif reads is not None:
                                await read_lists(load, case, reads, reference)
                            else:
                                result["scheduled"] = options.seconds * 20
                                await load.writes(case, options.seconds, profiles)
                        if "scheduled" in result:
                            target = result["settle"]["notifications"] + load.expected_pushes
                            result["notifications_pending"] = max(0, target - await received(stack))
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

                if cases == ["capacity"]:
                    for case in CAPACITY:
                        await run(case)
                elif cases == ["lists"]:
                    await run("cold", 1)
                    for case in ("warm", "backlog", "mixed"):
                        warmup = DiagnosticLoad(http, data, tls, endpoint)
                        await read_lists(warmup, case, 5, reference)
                        require(
                            not warmup.errors,
                            f"Read warmup failed: {dict(warmup.errors)}",
                        )
                        await run(case, options.list_samples)
                    await advance(db, ids[:1])
                    await run("one_changed", 1)
                    await advance(db, ids)
                    await run("all_changed", 1)
                    await restore_lists(db, ids)
                else:
                    await settle(stack, target)
                    warmup = DiagnosticLoad(http, data, tls, endpoint)
                    await warmup.samples("combined", 1)
                    require(not warmup.errors, f"Write warmup failed: {dict(warmup.errors)}")
                    for case in cases:
                        await run(case)
        if set(options.cases) - {"lists", "capacity"}:
            async with asyncio.timeout(240):
                report["queues"] = await stack.drain()
            report["written"] = await db.fetchval("SELECT count(*) FROM messages") - 100_199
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
        "list_samples": options.list_samples,
        "diagnostics": options.diagnostics,
        "runs": [],
    }
    try:
        asyncio.run(measure(options, report))
    finally:
        report["finished_utc"] = datetime.now(UTC).isoformat()
        report["accepted"] = sum(r.get("accepted", 0) for r in report["runs"])
        report["passed"] = (
            report["complete"]
            and all(r["complete"] and not r["errors"] for r in report["runs"])
            and report["accepted"] == report.get("written", 0)
        )
        save(report, options.output)
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
