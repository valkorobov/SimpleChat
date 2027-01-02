"""Local 300 WSS transport-loss drill using the pilot generator.

All clients abort together. Read schedule alongside ready: the generator
may start ticket requests later than the nominal 1 ms ramp. Run with
--output pointing to a new file. No SSH or host sampling.
"""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
from time import monotonic
from unittest.mock import patch

import httpx
import session_metrics
from failures import require
from fixture import environment
from presence_pilot import drain, visits
from realtime_pilot import validate_window
from realtime_traffic import RealtimeTraffic
from storage_guard import verify_project

COUNT = 300


class TicketAudit(RealtimeTraffic):
    def __init__(self, *params):
        super().__init__(*params)
        self.seen = set()
        self.fresh = set()

    async def api(self, user, path, **kwargs):
        result = await super().api(user, path, **kwargs)
        if path == "/sessions/ws-tickets" and result:
            # Account indices and digests never leave the generator.
            digest = hashlib.sha256(result["ticket"].encode()).digest()
            if digest in self.seen:
                self.errors["duplicate_ticket"] += 1
            self.seen.add(digest)
            self.fresh.add(user)
        return result


async def window(stack, traffic, phase, seconds):
    owner = stack.realtime_metadata["owner"]
    before = await session_metrics.realtime_counters(stack)
    old = set(traffic.tabs)
    seen = len(traffic.seen)
    traffic.fresh.clear()
    start = monotonic()
    async with asyncio.timeout(seconds + 150):
        row = await traffic.command(
            {"phase": phase, "count": COUNT, "seconds": seconds, "presence": True}
        )
    # Background tasks keep polling between windows. Freeze the mutable
    # counters here, as the remote coordinator would on serialization.
    row["operations"] = {name: dict(counts) for name, counts in row["operations"].items()}
    row["duration_s"] = round(monotonic() - start, 3)
    after = await session_metrics.realtime_counters(stack)
    rpc = session_metrics.delta(before, after)
    row.update(
        owner=owner,
        seconds=seconds,
        rpc=rpc,
        visits=await visits(stack),
        fresh_tickets=len(traffic.seen) - seen,
        distinct_accounts=len(traffic.fresh),
        sent_minus_received=session_metrics.check_realtime_routing(rpc),
    )
    row.pop("bounds")
    row.pop("list_failures")
    problems = validate_window(row, COUNT, True)
    if phase in ("connect", "reconnect"):
        if row["distinct_accounts"] != COUNT or row["fresh_tickets"] != COUNT:
            problems["incorrect_ticket_count"] = 1
        for field in (
            "realtime_opened",
            "realtime_consume",
            "identity_consume",
            "identity_consume_results",
            "realtime_consume_results",
        ):
            if rpc[field] != COUNT:
                problems[field] = rpc[field]
    if phase == "reconnect":
        row["aborted"] = len(old)
        row["new_sockets"] = len(set(traffic.tabs) - old)
        if len(old) != COUNT or row["new_sockets"] != COUNT:
            problems["incomplete_replacement"] = 1
    row["errors"] = problems
    print(phase, row["sockets"], row["wss"], row["duration_s"], problems, flush=True)
    return row


async def run():
    async with (
        environment(None, inbox_mode="v1", realtime_probe=True) as (
            _,
            data,
            tls,
            endpoint,
            stack,
        ),
        httpx.AsyncClient(
            base_url="https://" + endpoint, verify=tls, timeout=30, trust_env=False
        ) as http,
    ):
        verify_project(stack)
        traffic = TicketAudit(http, data, tls, endpoint)
        seed = await traffic.command({"phase": "seed", "seconds": 10})
        require(
            not seed["errors"] and seed["accepted"] == 50,
            "Expected 50 prepared direct chats",
        )
        await drain(stack)
        result = {
            "impl": "go",
            "source_sha256": stack.realtime_metadata["source_sha256"],
            "windows": {},
        }
        before = await session_metrics.realtime_counters(stack)
        try:
            for phase, seconds in (("connect", 60), ("reconnect", 1), ("stable", 21)):
                row = await window(stack, traffic, phase, seconds)
                result["windows"][phase] = row
                if row["wss"] != COUNT or row["first_loss_s"] is not None:
                    break
        finally:
            close = await traffic.command({"phase": "close"})
        result["close_errors"] = close["errors"]
        result["queues"] = await drain(stack)
        rpc = session_metrics.delta(before, await session_metrics.realtime_counters(stack))
        result["rpc"] = rpc
        result["sent_minus_received"] = session_metrics.check_realtime_routing(rpc)
        result["complete"] = (
            len(result["windows"]) == 3
            and not result["close_errors"]
            and all(
                not row["errors"] and row["first_loss_s"] is None
                for row in result["windows"].values()
            )
            and rpc["realtime_opened"] == rpc["realtime_closed"] == COUNT * 2
        )
        print(
            "complete",
            result["complete"],
            "RPC differences",
            result["sent_minus_received"],
            flush=True,
        )
        return result


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    report = {"scope": "local-loopback", "count": COUNT}
    with (
        args.output.open("x") as output,
        patch.dict(
            os.environ,
            LOAD_SESSION="go",
            LOAD_CHAT_WORKERS="1",
            LOAD_CHAT_SEND_CONCURRENCY="4",
            LOAD_CHAT_READ="both",
            LOAD_PROFILE_OWNER="profile",
            LOAD_PROFILE_SESSION_OWNER="session",
            LOAD_PRESENCE_SESSION_OWNER="session",
        ),
    ):
        try:
            report.update(await run())
        except Exception as exc:  # noqa: BLE001 - redact failures
            report.update(complete=False, error=type(exc).__name__)
        json.dump(report, output, indent=2)
    if not report["complete"]:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
