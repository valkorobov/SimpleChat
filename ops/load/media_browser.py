"""Run existing Web upload, voice and forwarding tests against disposable Go Media.

The voice scenario feeds synthetic silence to the browser's real MediaRecorder.
All application requests, file transfers and Kafka jobs use the isolated stack.
Requires the exported Web bundle, cached pilot images and Playwright.
"""

import argparse
import asyncio
import hashlib
import json
import os
import tempfile
from pathlib import Path

from fixture import BACKEND
from media_pilot import project, save
from reads import require
from storage_guard import verify_project

CLIENT = BACKEND.parent / "client"
PLAYWRIGHT = CLIENT / "node_modules/.bin/playwright"
INDEX = CLIENT / "dist/index.html"
# Only the final voice test uses the real API. Other voice tests use fixture.ts.
CASES = {
    "media.spec.ts": "Загрузка документа, правка подписи",
    "voice.spec.ts": "Голосовые сообщения — удержание",
    "forwarding.spec.ts": "Пересылка сохраняет черновики",
}
PAIRS = (("K", "L"), ("VOICE_A", "VOICE_B"), ("FW", "FX"), ("FY", "FZ"))


async def browser_environment(stack):
    verify_project(stack)
    require(
        stack.media_pilot and stack.media_pilot.browser and not stack.reference_state,
        "An isolated Go Media browser project is required",
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("LOAD_", "SIMPLECHAT_", "COMPOSE_", "PLAYWRIGHT_JSON_"))
    }
    env.update(
        SIMPLECHAT_BASE_URL=stack.env["SIMPLECHAT_WEB_ORIGIN"],
        SIMPLECHAT_E2E_VOICE="1",
        SIMPLECHAT_E2E_FORWARDING="1",
    )
    # Do not call ./simplechat invites, which would target the default project.
    for names in PAIRS:
        issued = await stack.compose(
            "exec", "-T", "identity", "python", "-m", "simplechat.cli", "demo-invites"
        )
        for name, code in zip(names, json.loads(issued)["codes"], strict=True):
            env["SIMPLECHAT_INVITE_" + name] = code
    return env


def results(payload):
    cases = {}
    for suite in payload["suites"]:
        for spec in suite["specs"]:
            filename = Path(spec["file"]).name
            require(
                filename in CASES and spec["title"].startswith(CASES[filename]),
                "Unexpected Playwright scenario",
            )
            [test] = spec["tests"]
            [attempt] = test["results"]
            cases[filename] = {"status": attempt["status"], "ms": attempt["duration"]}
            if attempt["status"] != "passed":
                # Never export Playwright errors or request details to the report.
                for frame in attempt.get("error", {}).get("stack", "").splitlines():
                    if filename in frame:
                        print(filename, attempt["status"], frame.strip()[-180:], flush=True)
                        break
    return cases


async def scenarios(stack, browser, directory):
    print("Web ·", browser, flush=True)
    env = await browser_environment(stack)
    child = await asyncio.create_subprocess_exec(
        PLAYWRIGHT,
        "test",
        "--workers=1",
        "--browser=" + browser,
        "--output",
        directory / browser,
        "--reporter=json",
        "--grep",
        "|".join(CASES.values()),
        r"/(media|voice|forwarding)\.spec\.ts$",
        env=env,
        cwd=CLIENT,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, _ = await asyncio.wait_for(child.communicate(), timeout=360)
    finally:
        if child.returncode is None:
            child.terminate()
            await child.wait()
    report = json.loads(out)
    cases = results(report)
    print(browser, cases, flush=True)
    ok = (
        child.returncode == 0
        and not report["errors"]
        and cases.keys() == CASES.keys()
        and all(item["status"] == "passed" for item in cases.values())
    )
    return {"ok": ok, "cases": cases}


async def verify_jobs(stack, seen):
    # Confirm the browser published an actual voice message and a new asset
    # for the forward. A successful UI-only mock would leave these tables empty.
    await asyncio.wait_for(stack.drain(), 90)
    db = stack.databases["chat"]
    rows = await db.fetch("""
        SELECT id,kind,status,mime,digest,content_type,content_size,
               jsonb_array_length(waveform) AS bars
        FROM media_assets
    """)
    batch = [r for r in rows if r["id"] not in seen]
    seen.update(r["id"] for r in batch)
    states = {
        row["id"]: row["kind"]
        for row in await stack.databases["media"].fetch("SELECT id,kind FROM media_jobs")
    }
    voice = [r for r in batch if r["kind"] == "voice" and r["status"] == "attached"]
    # Chat clears copy_from when attaching a copy. Inspect the durable
    # completion type and check that the source file still has the same digest.
    attached = [r for r in batch if r["kind"] == "file" and r["status"] == "attached"]
    copies = [r for r in attached if states.get(r["id"]) == "media.copied"]
    originals = [r for r in attached if states.get(r["id"]) == "media.ready"]
    deleted = [r for r in batch if r["kind"] == "file" and r["status"] == "expired"]
    ok = (
        len(voice) == len(copies) == len(originals) == len(deleted) == 1
        and voice[0]["bars"] == 48
        and voice[0]["content_type"] == "audio/mp4"
        and voice[0]["content_size"] > 0
        and states.get(voice[0]["id"]) == "media.ready"
        and originals[0]["digest"] == copies[0]["digest"]
        and states.get(deleted[0]["id"]) == "media.deleted"
    )
    return {
        "ok": ok,
        "voice_inputs": [r["mime"] for r in voice],
        "forwarded": len(copies),
        "expired": len(deleted),
        "new_assets": len(batch),
    }


async def run(args, result):
    require(INDEX.is_file() and PLAYWRIGHT.is_file(), "Prepare client/dist and Playwright first")
    with tempfile.TemporaryDirectory(prefix="sc-media-web-") as directory:
        async with project(
            images=args.images,
            skip_build=True,
            signatures=args.signatures,
            record=result["project"],
            browser=True,
        ) as (http, stack):
            html = (await http.get("/")).raise_for_status().content
            require(html == INDEX.read_bytes(), "Unexpected web export")
            result["web_sha256"] = hashlib.sha256(html).hexdigest()
            result["image"] = stack.media_metadata["media_image"]
            result["signatures_sha256"] = stack.media_pilot.signatures_hash
            seen = set()
            for browser in args.browser or ["chromium", "webkit"]:
                tests = await scenarios(stack, browser, Path(directory))
                result["browsers"][browser] = tests
                tests["jobs"] = await verify_jobs(stack, seen)
                print(browser, "jobs", tests["jobs"], flush=True)
    require(result["project"].get("cleaned"), "Project cleanup not confirmed")
    require(
        all(b["ok"] and b["jobs"]["ok"] for b in result["browsers"].values()),
        "Incomplete browser scenarios or missing Go Media jobs",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--images", type=Path, required=True)
    parser.add_argument("--skip-build", action="store_true", required=True)
    parser.add_argument("--signatures", default=os.getenv("LOAD_MEDIA_SIGNATURES"))
    parser.add_argument("--browser", choices=("chromium", "webkit"), action="append")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not args.signatures:
        parser.error("Provide LOAD_MEDIA_SIGNATURES")
    result = {"complete": False, "project": {}, "browsers": {}}
    try:
        asyncio.run(asyncio.wait_for(run(args, result), timeout=1200))
        result["complete"] = True
    except BaseException as exc:
        result["error"] = type(exc).__name__
        raise
    finally:
        save(args.output, result)


if __name__ == "__main__":
    main()
