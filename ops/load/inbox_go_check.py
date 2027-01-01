"""Verify the Go Inbox routes through Caddy on a single disposable fixture."""

import argparse
import asyncio
import json
import os
import secrets
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import httpx
import session_metrics
from chat_write_parity import require, response_headers
from failures import recreate_peer, stopped
from fixture import HERE, environment, verify_inbox_mode
from inbox import prepare_mixed
from session_check import guard

# Test the deployed defaults, both snapshot producers and each supported resolver.
CASES = (
    ("split", "v1", "chat"),
    ("split", "v1", "chat-read"),
    ("split", "v2-preview", "chat-read"),
    ("combined", "v2", "chat-read"),
    ("go", "v1", "chat-read"),
    ("go", "v2-preview", "chat-read"),
)


def compare_response(name, baseline, candidate):
    # Preserve array order, temporal precision and JSON scalar types. Keep
    # credentials and response bodies out of error reports.
    for key, value in baseline.items():
        if json.dumps(value, sort_keys=True) == json.dumps(candidate[key], sort_keys=True):
            continue
        message = f"Inbox route mismatch in {name}, {key}"
        if key == "headers":
            expected, actual = Counter(value), Counter(candidate[key])
            changed = {header for header, _ in (expected - actual) + (actual - expected)}
            message += ": " + ", ".join(sorted(changed))
        raise RuntimeError(message)


async def switch(stack, session, mode, owner):
    stack.env.update(
        SIMPLECHAT_INBOX_SNAPSHOT=mode,
        SIMPLECHAT_INBOX_SNAPSHOT_OWNER=owner,
        SIMPLECHAT_INBOX_SESSION_OWNER="session" if session == "go" else "identity",
        SIMPLECHAT_INBOX_SESSION_MODE="split" if session == "split" else "combined",
    )
    await recreate_peer(stack, "inbox")
    await verify_inbox_mode(stack, mode)
    await stack.verify_inbox_image()
    actual_owner = await stack.compose(
        "exec", "-T", "inbox", "printenv", "SIMPLECHAT_INBOX_SNAPSHOT_OWNER"
    )
    require(actual_owner == owner, "Wrong snapshot producer")


async def check_hits(stack, traces):
    raw = await stack.compose(
        "exec",
        "-T",
        "inbox",
        "wget",
        "-qO-",
        "-T",
        "5",
        "http://127.0.0.1:8000/internal/diagnostics",
    )
    timings = json.loads(raw)
    previews = stack.env["SIMPLECHAT_INBOX_SNAPSHOT"] == "v2-preview"
    for name, count in (("cold", 0), ("warm", 200), ("deleted", 199), ("cache_offline", 0)):
        row = timings[traces[name]]
        require(row["count_hits"] == count, f"Wrong count hits in {name}")
        require(row["preview_hits"] == (count if previews else 0), f"Wrong preview hits in {name}")
    require(not any(row.get("invalid_snapshot") for row in timings.values()), "Unexpected fallback")


async def seed(stack, api, data):
    headers, chats, _, members = data
    await session_metrics.activity_fixture(stack, api, headers)
    db = stack.databases["chat"]
    await prepare_mixed(db)
    async with db.transaction():
        # A nonzero unread count, a stable pin, and a receipt on another direct.
        await db.execute(
            """UPDATE messages SET sender_id=(
               SELECT account_id FROM memberships WHERE chat_id=$1 AND id<>$2
               ) WHERE chat_id=$1""",
            UUID(chats[51]),
            members[51, 200],
        )
        await db.execute(
            "UPDATE memberships SET pinned_at=opened_at,muted=true WHERE id=$1", members[51, 200]
        )
        await db.execute(
            """INSERT INTO read_receipts(chat_id,sender_id,spans)
               SELECT chat_id,account_id,'{[0,1)}' FROM memberships WHERE id=$1""",
            members[52, 200],
        )
        await db.execute(
            """INSERT INTO user_blocks(blocker_id,blocked_id,created_at)
               SELECT a.account_id,b.account_id,now() FROM memberships a
               JOIN memberships b ON b.chat_id=a.chat_id AND b.id<>a.id WHERE a.id=$1""",
            members[53, 200],
        )


async def replay(stack, api, data, session, *, outage):
    headers, chats, _, members = data
    web, ios = headers[200], headers[2]
    chat, cache, identity = (stack.databases[k] for k in ("chat", "inbox", "identity"))
    await cache.execute("TRUNCATE inbox_counts")
    steps = {}
    traces = {}

    async def read(name, actor=web, query="", status=200):
        traces[name] = secrets.token_hex(16)
        response = await api.get(
            "/v1/chats" + query, headers=actor | {"X-Load-Trace": traces[name]}
        )
        require(
            response.status_code == status, f"{name}: expected {status}, got {response.status_code}"
        )
        steps[name] = {
            "status": response.status_code,
            "headers": response_headers(response),
            "body": response.json(),
        }
        return steps[name]["body"]

    # A successful fallback to a different resolver must not mask a routing error.
    resolver = SimpleNamespace(session_mode=session, compose=stack.compose)
    before = await session_metrics.counters(resolver)
    cold = await read("cold")
    after = await session_metrics.counters(resolver)
    keys = ("resolve", "security_preview", "resolve_inbox")
    expected = (1, 1, 0) if session == "split" else (0, 0, 1)
    require(tuple(after[k] - before[k] for k in keys) == expected, "Unexpected session routing")
    items = cold["items"]
    require(len(items) == 200 and cold["system"]["unread_count"] == 2, "Incomplete web list")
    require(items[0]["chat_id"] == chats[51] and items[0]["unread_count"] == 1, "Invalid pin")
    require(
        any(i["read_receipts"] for i in items) and any(i["blocked_by_me"] for i in items),
        "Missing receipt or block",
    )
    rows = "SELECT membership_id,cached_at FROM inbox_counts ORDER BY membership_id"
    cached = await cache.fetch(rows)
    require(len(cached) == 200, "Missing cache entries")
    require(await read("warm") == cold, "Warm list changed")
    require(await cache.fetch(rows) == cached, "Unexpected writes on a count hit")
    hidden = await read("hidden", ios)
    saved = await read("saved", ios, "?include_saved=true")
    require(
        {i["kind"] for i in saved["items"]} == {"group", "direct", "saved"}
        and [i for i in saved["items"] if i["kind"] != "saved"] == hidden["items"]
        and hidden["system"] is None
        and "saved_messages" not in hidden["capabilities"]
        and all(
            saved["capabilities"][k] for k in ("saved_messages", "forwarding", "voice_messages")
        ),
        "Invalid saved chat filter or capabilities",
    )
    await read("invalid_query", web, "?include_saved=invalid", 422)
    await read("bad_origin", web | {"Origin": "https://invalid.test"}, status=403)
    await read("bad_token", ios | {"Authorization": "Bearer invalid"}, status=401)
    await read("wrong_session", ios | {"X-Session-Id": web["X-Session-Id"]}, status=401)
    sid = UUID(web["X-Session-Id"])
    await identity.execute("UPDATE sessions SET revoked_at=now() WHERE id=$1", sid)
    try:
        await read("revoked", status=401)
    finally:
        await identity.execute("UPDATE sessions SET revoked_at=NULL WHERE id=$1", sid)

    # The same committed fixture states and microsecond timestamps are replayed
    # with each route. Keep the edits out of the public write pipeline.
    target = UUID(chats[51])
    async with chat.transaction():
        await chat.execute("UPDATE chats SET last_event_seq=2 WHERE id=$1", target)
        await chat.execute(
            """UPDATE messages SET text='',deleted_at=created_at+interval '1 second',
               updated_seq=2 WHERE chat_id=$1""",
            target,
        )
    changed = await read("deleted")
    item = changed["items"][0]
    require(
        item["last_event_seq"] == "2"
        and not item["unread_count"]
        and item["last_message"]["deleted_at"]
        and not item["last_message"]["text"],
        "Stale preview after deletion",
    )
    async with chat.transaction():
        await chat.execute("UPDATE chats SET last_event_seq=1 WHERE id=$1", target)
        await chat.execute(
            """UPDATE messages SET text='Synthetic history 1',deleted_at=NULL,
               updated_seq=1 WHERE chat_id=$1""",
            target,
        )
    async with cache.transaction():
        await cache.execute("LOCK TABLE inbox_counts IN ACCESS EXCLUSIVE MODE")
        require(await read("cache_offline") == cold, "Cache failure exposed stale data")
    # Discard the intentionally rewound fixture version before testing recovery.
    await cache.execute("DELETE FROM inbox_counts WHERE membership_id=$1", members[51, 200])
    require(await read("cache_recovered") == cold, "Cache recovery changed the list")
    require(
        await cache.fetchval(
            "SELECT EXISTS(SELECT FROM inbox_counts WHERE membership_id=$1)", members[51, 200]
        ),
        "Cache did not refill",
    )
    old = await chat.fetchval(
        "DELETE FROM memberships m WHERE id=$1 RETURNING to_jsonb(m)::text", members[0, 2]
    )
    try:
        removed = await read("removed", ios)
        require([i["kind"] for i in removed["items"]] == ["direct"], "Leaked group after removal")
        require(
            not await cache.fetchval(
                "SELECT EXISTS(SELECT FROM inbox_counts WHERE membership_id=$1)", members[0, 2]
            ),
            "Stale membership remained",
        )
    finally:
        await chat.execute(
            "INSERT INTO memberships SELECT * FROM jsonb_populate_record(NULL::memberships,$1::jsonb)",
            old,
        )
    require(await read("restored", ios) == hidden, "Group missing after restore")
    if outage:
        async with stopped(stack, "chat-read"):
            await read("chat_read_offline", status=503)
        require(await read("chat_read_recovered") == cold, "Wrong list after reader recovery")
    await check_hits(stack, traces)
    return steps


async def compare(stack, api, data):
    await guard(stack)
    await seed(stack, api, data)
    base = stack.command
    original_env = stack.env
    stack.env = original_env.copy()
    stack.command = [*base, "-f", str(HERE / "inbox-diagnostics.yaml")]
    try:
        # Keep the default route as reference. Only the snapshot producer and
        # session resolver change, never the public contract or the database.
        results = []
        baseline = None
        for session, mode, owner in CASES:
            print(f"Checking {session}, {mode}, {owner}", flush=True)
            await switch(stack, session, mode, owner)
            outage = (session, mode) == ("go", "v2-preview")
            steps = await replay(stack, api, data, session, outage=outage)
            if baseline is None:
                baseline = steps
            else:
                extra = {"chat_read_offline", "chat_read_recovered"} if outage else set()
                require(steps.keys() == baseline.keys() | extra, "Different request collections")
                for name, response in baseline.items():
                    compare_response(name, response, steps[name])
            results.append(
                {
                    "session": session,
                    "snapshot": mode,
                    "owner": owner,
                    "checked": len(steps),
                    "statuses": Counter(s["status"] for s in steps.values()),
                }
            )

        # Switch from Go Session and v2-preview back to the default route
        # without truncating the counters. The new process must reuse them.
        rows = "SELECT membership_id,cached_at FROM inbox_counts ORDER BY membership_id"
        db = stack.databases["inbox"]
        cached = await db.fetch(rows)
        require(len(cached) >= 200, "Missing cache entries before restart")
        await switch(stack, *CASES[0])
        restored = await api.get("/v1/chats", headers=data[0][200])
        require(
            restored.status_code == 200 and restored.json() == baseline["warm"]["body"],
            "Incorrect list after restoring the default route",
        )
        require(await db.fetch(rows) == cached, "Unexpected cache writes after restart")
        await guard(stack)
        return {
            "cases": results,
            "backend_sha256": stack.source,
            "go_image": stack.inbox_metadata["inbox_image"],
            "cache_reused": True,
        }
    finally:
        stack.command = base
        stack.env = original_env


async def check():
    with patch.dict(
        os.environ,
        LOAD_CHAT_READ="both",
        LOAD_SESSION="go",
        LOAD_CHAT_WORKERS="1",
        LOAD_CHAT_SEND_CONCURRENCY="4",
        LOAD_SESSION_WORKLOAD="standard",
    ):
        async with (
            environment(None, inbox_mode="v1", write_features=True) as (
                _,
                data,
                tls,
                endpoint,
                stack,
            ),
            httpx.AsyncClient(
                base_url="https://" + endpoint,
                verify=tls,
                trust_env=False,
                headers={"Accept-Encoding": "identity"},
                timeout=15,
            ) as api,
        ):
            return await compare(stack, api, data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = json.dumps(asyncio.run(check()), indent=2)
    if args.output:
        args.output.write_text(report + "\n")
    print(report)
