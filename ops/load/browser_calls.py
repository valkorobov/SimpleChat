"""Measure Chromium calls on a running, disposable sc-calls* Compose project."""

import argparse
import asyncio
import json
import os
import re
import tempfile
from pathlib import Path
from time import perf_counter

from read_metrics import cpu_metrics, inspect, observers

ROOT = Path(__file__).resolve().parents[2]


class TestProject:
    def __init__(self):
        self.env = os.environ.copy()
        self.name = self.env.get("COMPOSE_PROJECT_NAME", "")
        if not re.fullmatch(r"sc-(?:calls|load)[a-z0-9_-]+", self.name):
            raise SystemExit(
                "Set COMPOSE_PROJECT_NAME to your disposable sc-calls* or sc-load* project"
            )
        cli = Path(self.env.get("SIMPLECHAT_E2E_CLI", "")).resolve()
        self.backend = cli.parent / "backend"
        if not cli.is_file() or not (self.backend / "compose.yaml").is_file():
            raise SystemExit("Set SIMPLECHAT_E2E_CLI to the project's simplechat script")
        self.env["SIMPLECHAT_E2E_CLI"] = str(cli)

    async def compose(self, *args):
        return await inspect(
            self, "compose", "-p", self.name, "-f", str(self.backend / "compose.yaml"), *args
        )

    async def roles(self):
        binding = await self.compose("port", "web", "8443")
        host, _, port = binding.rpartition(":")
        if (
            host != "127.0.0.1"
            or not port.isdecimal()
            or self.env.get("SIMPLECHAT_BASE_URL")
            not in {f"https://localhost:{port}", f"https://127.0.0.1:{port}"}
        ):
            raise SystemExit(
                "SIMPLECHAT_BASE_URL must match the test project's loopback HTTPS port"
            )
        services = (await self.compose("config", "--services")).splitlines()
        return ("realtime", "calls") if "calls" in services else ("realtime",)


def rpc_counts(metrics):
    """Include all callers of Identity.resolve, not only calls from the signal service."""
    routes = {
        path: 0 for path in ("/internal/calls/peers", "/internal/calls/live", "/internal/resolve")
    }
    for row in metrics.splitlines():
        if not row.startswith("simplechat_http_duration_seconds_count{"):
            continue
        route = re.search(r'\bhttp_route="([^"]+)"', row)
        if route and route[1] in routes:
            routes[route[1]] += int(float(row.split("} ", 1)[1].split()[0]))
    if not routes["/internal/resolve"]:
        raise RuntimeError("Missing Identity HTTP metrics. Enable telemetry on the entire stack.")
    return routes


async def rpc_snapshot(stack):
    # Keep the 5s OTLP export and the collector's 1s batch outside the measured window.
    await asyncio.sleep(7)
    return rpc_counts(
        await stack.compose(
            "exec",
            "-T",
            "identity",
            "curl",
            "-q",
            "--noproxy",
            "*",
            "-fsS",
            "--max-time",
            "3",
            "http://collector:8889/metrics",
        )
    )


async def observe_phase(process, directory, name, snapshot, telemetry):
    async def wait_for(action):
        marker = directory / f"{name}.{action}"
        while not marker.exists():
            if process.returncode is not None:
                return None
            await asyncio.sleep(0.01)
        return marker

    start = await wait_for("start")
    if not start:
        return None
    rpc_start = await rpc_snapshot(telemetry) if telemetry else {}
    before, _ = await snapshot()
    begin = perf_counter()
    start.with_suffix(".start.done").touch()
    finish = await wait_for("finish")
    elapsed = perf_counter() - begin
    after, memory = await snapshot()
    extra = {}
    if finish:
        if telemetry:
            rpc_end = await rpc_snapshot(telemetry)
            delta = {key: rpc_end[key] - count for key, count in rpc_start.items()}
            if min(delta.values()) < 0:
                raise RuntimeError("RPC counters reset during the test")
            extra["rpc_requests"] = delta
        finish.with_suffix(".finish.done").touch()
    cpu = cpu_metrics(before, after, 0)
    return {
        "complete": finish is not None,
        "seconds": round(elapsed, 3),
        "cpu_percent": {
            role: round(100 * value / elapsed, 3) for role, value in cpu["seconds"].items()
        },
        "stack_cpu_percent": round(100 * cpu["stack_seconds"] / elapsed, 3),
        "rss": memory,
        **extra,
    }


async def measure(stack, seconds, directory, rpc=False):
    roles = await stack.roles()
    report = directory / "report.json"
    env = stack.env | {
        "SIMPLECHAT_E2E_CALL_REPORT": str(report),
        "SIMPLECHAT_E2E_CALL_SYNC": str(directory),
        "SIMPLECHAT_E2E_CALL_HOLD_SECONDS": str(seconds),
    }
    resources = {}
    # Keep the monitored services identical with and without the telemetry profile.
    telemetry = ("collector", "tempo", "loki", "prometheus", "grafana")
    async with observers(stack, memory_roles=roles, exclude=telemetry) as snapshot:
        process = await asyncio.create_subprocess_exec(
            "pnpm",
            "run",
            "test:e2e",
            "--browser=chromium",
            "callsBenchmark.spec.ts",
            cwd=ROOT / "client",
            env=env,
        )
        try:
            async with asyncio.timeout(240 + seconds * 3):
                for name in ("chat", "audio", "video"):
                    resources[name] = await observe_phase(
                        process, directory, name, snapshot, stack if rpc else None
                    )
                    if not resources[name] or not resources[name]["complete"]:
                        break
                code = await process.wait()
        finally:
            if process.returncode is None:
                process.terminate()
                await process.wait()

    data = json.loads(report.read_text()) if report.exists() else {"ok": False, "phases": []}
    data["project"] = stack.name
    data["owner"] = roles[-1]
    data["seconds_per_phase"] = seconds
    for phase in data["phases"]:
        phase["resources"] = resources.get(phase["name"])
    data["ok"] = (
        data["ok"]
        and code == 0
        and len(data["phases"]) == 3
        and all(p["resources"] and p["resources"]["complete"] for p in data["phases"])
    )
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--seconds", type=int, default=3, help="Messages per phase, one per second")
    parser.add_argument("--rpc", action="store_true", help="Extra run with OTLP metrics enabled")
    args = parser.parse_args()
    if args.seconds < 1:
        parser.error("--seconds must be positive")
    if args.output.exists() or not args.output.parent.is_dir():
        parser.error("Choose a fresh output filename in an existing directory")
    with tempfile.TemporaryDirectory() as directory:
        report = asyncio.run(measure(TestProject(), args.seconds, Path(directory), args.rpc))
    with args.output.open("x") as output:
        json.dump(report, output, indent=2)
        output.write("\n")
    if not report["ok"]:
        raise SystemExit("Browser benchmark failed, see the partial report")


if __name__ == "__main__":
    main()
