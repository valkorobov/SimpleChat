"""Exercise Realtime restarts in two real Chromium contexts.

Prepare client dependencies, run pnpm run build:web and install Playwright
Chromium in client/. From the repository root run
backend/.venv/bin/python ops/load/realtime_browser.py.
"""

import asyncio
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx
from failures import require
from fixture import BACKEND, environment
from storage_guard import verify_project

CLIENT = BACKEND.parent / "client"
PLAYWRIGHT = CLIENT / "node_modules/.bin/playwright"


async def receivers(stack, http):
    # These two processes stay up during the restart. Read them with Realtime
    # stopped to avoid attributing a final active check to the new process.
    result = {}
    for service in ("identity", "session"):
        port = await stack.port(service, 8000)
        headers = (
            {"X-Internal-Token": stack.env["SIMPLECHAT_INTERNAL_TOKEN"]}
            if service == "identity"
            else {}
        )
        response = await http.get(f"http://127.0.0.1:{port}/internal/stats", headers=headers)
        counts = response.raise_for_status().json()
        # -check-active also runs on startup, using a non-existent session.
        # Only count successful results for the browser sessions.
        counter = "consume_results" if service == "identity" else "active_results"
        result[counter] = counts[counter]
    return result


def verify_route(before, after):
    delta = {key: after[key] - value for key, value in before.items()}
    require(delta["active_results"] > 0, "Session did not check active sessions")
    require(delta["consume_results"] >= 2, "Both browsers must redeem tickets with Identity")
    print(
        f"Session active: {delta['active_results']}, Identity consume: {delta['consume_results']}",
        flush=True,
    )


async def stage(child, marker):
    async with asyncio.timeout(90):
        while not marker.exists():
            if child.returncode is not None:
                raise RuntimeError(f"Browser stopped before {marker.name}")
            await asyncio.sleep(0.15)


async def restart(stack, folder, http):
    verify_project(stack)
    issued = await stack.compose(
        "exec", "-T", "identity", "python", "-m", "simplechat.cli", "demo-invites"
    )
    a, b = json.loads(issued)["codes"]
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("LOAD_", "SIMPLECHAT_", "COMPOSE_"))
    }
    env.update(
        SIMPLECHAT_BASE_URL=stack.env["SIMPLECHAT_WEB_ORIGIN"],
        SIMPLECHAT_E2E_REALTIME_DIR=str(folder),
        SIMPLECHAT_INVITE_A=a,
        SIMPLECHAT_INVITE_B=b,
    )
    baseline = await receivers(stack, http)
    child = await asyncio.create_subprocess_exec(
        PLAYWRIGHT,
        "test",
        "--workers=1",
        "--browser=chromium",
        "--output",
        folder / "playwright",
        "realtimeCutover.spec.ts",
        cwd=CLIENT,
        env=env,
    )
    try:
        for i in range(4):
            stop = folder / f"stop-{i}"
            start = folder / f"start-{i}"
            await stage(child, stop)
            await stack.compose("stop", "--timeout", "15", "realtime")
            require(
                not await stack.compose("ps", "--status", "running", "-q", "realtime"),
                "Expected a gap without Realtime",
            )
            after = await receivers(stack, http)
            verify_route(baseline, after)
            baseline = after
            stop.with_suffix(".done").touch()
            # Chat Write is still available. Wait for the browser to post
            # during the outage before starting the replacement.
            await stage(child, start)
            await stack.restart_realtime()
            start.with_suffix(".done").touch()
        require(await asyncio.wait_for(child.wait(), 120) == 0, "Chromium restart failed")
        verify_route(baseline, await receivers(stack, http))
    finally:
        if child.returncode is None:
            child.terminate()
            await child.wait()


async def check():
    if not (CLIENT / "dist/index.html").is_file() or not PLAYWRIGHT.is_file():
        raise RuntimeError("Run pnpm install and pnpm run build:web in client/ first")
    with (
        tempfile.TemporaryDirectory(prefix="sc-realtime-browser-") as directory,
        patch.dict(
            os.environ,
            LOAD_SESSION="go",
            LOAD_CHAT_READ="both",
            LOAD_PROFILE_OWNER="profile",
        ),
    ):
        async with (
            environment(
                None,
                inbox_mode="v1",
                typing=True,
                realtime_probe=True,
                realtime_browser=True,
            ) as (_, _, _, _, stack),
            httpx.AsyncClient(trust_env=False) as http,
        ):
            await restart(stack, Path(directory), http)
            await asyncio.wait_for(stack.drain(), 90)
            print("Outbox and Kafka drained", flush=True)


if __name__ == "__main__":
    asyncio.run(check())
