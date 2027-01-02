"""Local access checks. Optional Docker CPU sample, separate from the guarded Pi pilot."""

import argparse
import asyncio
import json
import os
from unittest.mock import patch

import access_metrics
import httpx
import session_metrics
from fixture import environment
from pilot_setup import Preparation
from presence_pilot import drain, prepare_large, visits
from read_metrics import cpu_metrics, observers
from realtime_pilot import pilot_settings, validate_window
from realtime_traffic import RealtimeTraffic


async def run(owner, mixed, paced=False):
    setup = Preparation({}) if paced else None
    async with (
        environment(
            None, inbox_mode="v1", realtime_probe=True, access_probe=True, typing=True, setup=setup
        ) as (
            _,
            data,
            tls,
            endpoint,
            stack,
        ),
        httpx.AsyncClient(
            base_url="https://" + endpoint, verify=tls, timeout=30, trust_env=False
        ) as http,
        observers(stack, memory_roles=()) as snapshot,
    ):
        if setup:
            print("Verified", owner, setup.data["verified"], flush=True)
        traffic = RealtimeTraffic(http, data, tls, endpoint)
        seed = await traffic.command({"phase": "seed", "seconds": 10})
        if seed["errors"] or seed["accepted"] != 50:
            raise RuntimeError("Missing seed messages")
        await drain(stack)
        baseline = await access_metrics.counters(stack)
        try:
            windows = [("connect", 15), ("typing", 15), ("large", 10)]
            if mixed:
                windows.insert(1, ("mixed", 60))
            for phase, seconds in windows:
                if phase == "large":
                    await traffic.command({"phase": "prepare_large"})
                    await prepare_large(stack)
                before = await access_metrics.counters(stack)
                rpc = await session_metrics.realtime_counters(stack)
                start, _ = await snapshot(cpu_only=True)
                row = await traffic.command(
                    {
                        "phase": phase,
                        "seconds": seconds,
                        "count": 102,
                        "rate": 5,
                        "presence": True,
                        "typing": True,
                    }
                )
                end, _ = await snapshot(cpu_only=True)
                row.update(
                    seconds=seconds,
                    rate=5 if phase == "mixed" else None,
                    visits=await visits(stack),
                    rpc=session_metrics.delta(rpc, await session_metrics.realtime_counters(stack)),
                )
                counts = session_metrics.delta(before, await access_metrics.counters(stack))
                _, errors = access_metrics.routing(counts, owner, phase)
                errors.update(validate_window(row, 102, True))
                if phase == "mixed":
                    await drain(stack)
                    if (row["accepted"], row["delivered"], row["retries"]) != (300, 300, 60):
                        errors["incomplete_mixed"] = 1
                    if row["sockets"]["hints_covered"] != 600:
                        errors["incomplete_hints"] = 1
                cpu = cpu_metrics(start, end, 0)
                print(
                    json.dumps(
                        {
                            "owner": owner,
                            "phase": phase,
                            "seconds": seconds,
                            "cpu_s": cpu["seconds"] | {"stack": cpu["stack_seconds"]},
                            "access": counts,
                            "errors": errors,
                            **{
                                k: row[k]
                                for k in (
                                    "wss",
                                    "accepted",
                                    "delivered",
                                    "retries",
                                    "sockets",
                                    "operations",
                                    "milliseconds",
                                )
                            },
                        }
                    ),
                    flush=True,
                )
                print(
                    owner,
                    phase,
                    row["wss"],
                    {method: counts[f"{owner}_{method}"] for method in access_metrics.CLIENTS},
                    errors,
                    flush=True,
                )
                if errors or row["first_loss_s"] is not None:
                    raise RuntimeError("Failed loopback access workload")
        finally:
            closed = await traffic.command({"phase": "close"})
        await drain(stack)
        counts = session_metrics.delta(baseline, await access_metrics.counters(stack))
        _, errors = access_metrics.routing(counts, owner, "final")
        if errors or closed["errors"]:
            raise RuntimeError(f"Incomplete loopback access check: {errors}, {closed['errors']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mixed", action="store_true", help="Also send 5 messages/s for 60 s")
    parser.add_argument("--owner", choices=("chat", "chat-read"))
    parser.add_argument("--paced", action="store_true", help="Verify paced history locally")
    args = parser.parse_args()
    for owner in [args.owner] if args.owner else ["chat", "chat-read"]:
        with patch.dict(os.environ, pilot_settings(owner)):
            asyncio.run(run(owner, args.mixed, args.paced))
