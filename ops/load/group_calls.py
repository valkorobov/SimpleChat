"""One disposable SimpleChat stack. 300 chat clients plus isolated real WebRTC endpoints."""

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import tempfile
from pathlib import Path
from time import monotonic
from uuid import uuid4

import httpx
from check import violations
from fixture import BACKEND, environment
from read_metrics import cpu_metrics, observers
from run import Load

CLIENT = BACKEND.parent / "client"
BASE = "/v1/calls/rooms"


async def group(stack, count):
    # Accounts outside the 300 WSS and their 199 additional direct peers.
    identity = stack.databases["identity"]
    accounts = await identity.fetch(
        "SELECT id FROM accounts ORDER BY login DESC LIMIT $1", count
    )
    db = stack.databases["chat"]
    chat = uuid4()
    await db.execute(
        "INSERT INTO chats(id,kind,title,created_at) VALUES($1,'group','Media',now())",
        chat,
    )
    headers = []
    owner = uuid4()
    for i, record in enumerate(accounts):
        sid = uuid4()
        token = secrets.token_urlsafe(32)
        await identity.execute(
            """
            INSERT INTO sessions(id,account_id,client,device_name,created_at,last_user_activity_at,
              generation,access_hash,access_expires_at)
            VALUES($1,$2,'ios','Room',now(),now(),1,$3,now()+interval '30 minutes')
        """,
            sid,
            record["id"],
            hashlib.sha256(token.encode()).digest(),
        )
        await db.execute(
            """
            INSERT INTO memberships(id,chat_id,account_id,role,opened_at) VALUES($1,$2,$3,$4,now())
        """,
            owner if i == 0 else uuid4(),
            chat,
            record["id"],
            "member" if i else "owner",
        )
        headers.append(
            {
                "X-SimpleChat-Client": "ios",
                "Authorization": "Bearer " + token,
                "X-Session-Id": str(sid),
            }
        )
    return headers, {"chat_id": str(chat), "membership_id": str(owner)}


async def wait(path, child):
    async with asyncio.timeout(50):
        while not path.exists():
            if child.returncode is not None:
                raise RuntimeError("Browser media check failed")
            await asyncio.sleep(0.2)


async def chat_metrics(load, smoke, snapshot, child=None):
    cpu_start, _ = await snapshot()
    started = monotonic()
    if child is None:
        await load.run(smoke)
    else:
        async with asyncio.TaskGroup() as tests:
            traffic = tests.create_task(load.run(smoke))
            browser = tests.create_task(child.wait())
            done, _ = await asyncio.wait(
                (traffic, browser), return_when=asyncio.FIRST_COMPLETED
            )
            if browser in done:
                raise RuntimeError(
                    "Browser stopped before the end of the chat workload"
                )
            browser.cancel()
    cpu_end, memory = await snapshot()
    elapsed = monotonic() - started
    return {
        "seconds": round(elapsed, 2),
        "cpu_percent": {
            k: round(value * 100 / elapsed, 3)
            for k, value in cpu_metrics(cpu_start, cpu_end, 0)["seconds"].items()
        },
        "memory": memory,
    }


async def measure(client, stack, load, options, folder, snapshot):
    headers, owner = await group(stack, options.clients)
    if options.control:
        print("Control. No media participants", flush=True)
        metrics = await chat_metrics(load, options.smoke, snapshot)
        return dict(metrics, clients=0, cameras=0, prepared=options.clients)
    endpoints = [str(uuid4()) for _ in headers]

    async def post(user, path, **args):
        result = await client.post(
            BASE + path, headers=headers[user], json=dict(args, request_id=str(uuid4()))
        )
        return result.raise_for_status().json()

    created = await post(
        0, "", **owner, access="members", media="video" if options.cameras else "audio"
    )
    path = "/" + created["room"]["id"] + "/"
    # Start first, then admit the rest. Never pass an admission token on the command line.
    grants = []
    for i, ep in enumerate(endpoints):
        result = await post(i, path + ("join" if i else "start"), endpoint_id=ep)
        grants.append(
            {"identity": result["room"]["self_id"], "token": result["rtc"]["token"]}
        )
    session = folder / "meeting"
    report = folder / "rtp.json"
    session.write_text(json.dumps(grants))
    child = await asyncio.create_subprocess_exec(
        str(CLIENT / "node_modules/.bin/playwright"),
        "test",
        "groupCallsBenchmark.spec.ts",
        "--output",
        str(folder / "playwright"),
        cwd=CLIENT,
        env={
            **os.environ,
            "SIMPLECHAT_E2E_GROUP_SESSION": str(session),
            "SIMPLECHAT_E2E_GROUP_REPORT": str(report),
            "SIMPLECHAT_E2E_GROUP_CLIENTS": str(options.clients),
            "SIMPLECHAT_E2E_GROUP_CAMERAS": str(options.cameras),
            "SIMPLECHAT_E2E_GROUP_SECONDS": "60" if options.smoke else "1100",
        },
    )
    try:
        await wait(folder / "meeting.ready", child)
        session.unlink()
        print("All media endpoints connected. Starting chat workload", flush=True)
        metrics = await chat_metrics(load, options.smoke, snapshot, child)
        (folder / "meeting.stop").touch()
        await wait(folder / "meeting.measured", child)
        await post(0, path + "end", endpoint_id=endpoints[0])
        if await child.wait():
            raise RuntimeError("Browser cleanup or media verification failed")
        result = json.loads(report.read_text())
        return result | metrics
    finally:
        if child.returncode is None:
            child.terminate()
            await child.wait()


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--clients", type=int, choices=(3, 4, 6, 8), default=3)
    parser.add_argument("--cameras", type=int)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument(
        "--control", action="store_true", help="Same stack and data without a call"
    )
    parser.add_argument("--root", type=Path, default=BACKEND.parent)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.cameras is None:
        args.cameras = args.clients
    if not 0 <= args.cameras <= args.clients or args.output.exists():
        parser.error("Choose a valid camera count and a new output file")
    async with (
        environment(None, group_calls=True, backend=args.root / "backend") as (
            db,
            data,
            tls,
            endpoint,
            stack,
        ),
        httpx.AsyncClient(
            base_url="https://" + endpoint, verify=tls, trust_env=False, timeout=10
        ) as client,
    ):
        load = Load(client, data, tls, endpoint)
        try:
            async with observers(
                stack, memory_roles=("calls", "realtime", "chat")
            ) as snapshot:
                with tempfile.TemporaryDirectory() as folder:
                    media = await measure(
                        client, stack, load, args, Path(folder), snapshot
                    )
        finally:
            await load.close()
        report = await load.report(db, args.smoke, stack)
        report["group_control" if args.control else "group_call"] = media
        args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        errors = list(violations(report))
        if errors:
            raise SystemExit("\n".join(errors))
        print(
            "Passed:",
            report["delivered"],
            "messages,",
            media["clients"],
            "participants",
        )


if __name__ == "__main__":
    asyncio.run(main())
