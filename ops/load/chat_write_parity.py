"""Verify Go Chat Write with both read configurations on identically seeded stacks."""

import argparse
import asyncio
import json
import os
from collections import Counter
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from unittest.mock import patch
from uuid import NAMESPACE_URL, UUID, uuid5

import fixture
import httpx


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def identifier(label):
    return uuid5(NAMESPACE_URL, "urn:simplechat:parity:" + label)


async def snapshot(db, chat):
    # One snapshot per request catches changes subsequently hidden by a delete,
    # duplicate work on retries and failed writes that consumed a sequence.
    return json.loads(
        await db.fetchval(
            """
            SELECT jsonb_build_object(
                'sequence', (SELECT last_event_seq FROM chats WHERE id=$1),
                'messages', ARRAY(SELECT to_jsonb(m) FROM messages m
                    WHERE chat_id=$1 ORDER BY created_seq),
                'reactions', ARRAY(SELECT to_jsonb(r) FROM message_reactions r
                    JOIN messages m ON m.id=r.message_id WHERE m.chat_id=$1
                    ORDER BY m.created_seq, r.account_id, r.emoji_id),
                'events', ARRAY(SELECT to_jsonb(e) FROM chat_events e
                    WHERE chat_id=$1 ORDER BY seq),
                'outbox', ARRAY(SELECT to_jsonb(o)-'id' FROM service_outbox o ORDER BY id)
            )
            """,
            chat,
        )
    )


def response_headers(response):
    headers = response.headers
    # Caddy and the upstream can each add the same protection. Require the
    # expected values, then compare every occurrence (including duplicates).
    require(set(headers.get_list("cache-control")) == {"no-store"}, "Cache-Control")
    require(
        set(headers.get_list("x-content-type-options")) == {"nosniff"},
        "X-Content-Type-Options",
    )
    require(headers.get("content-type") == "application/json", "Content-Type")
    if "content-length" in headers:
        require(int(headers["content-length"]) == len(response.content), "Content-Length")
    # Server identifies the implementation. Date and JSON wire length can vary.
    return sorted(
        (key, value)
        for key, value in headers.multi_items()
        if key not in {"date", "server", "content-length"}
    )


def normalize(steps):
    # Only IDs generated during these requests may vary. Each use in a response,
    # journal entry or push payload must refer to the same committed object.
    last = steps["events"]
    generated = [row["id"] for row in last["messages"]]
    generated.extend(row["event_id"] for row in last["outbox"])
    ids = {value: f"generated-{index}" for index, value in enumerate(generated)}
    require(len(ids) == len(generated), "Duplicate generated UUID")
    for value in ids:
        require(str(UUID(value)) == value and UUID(value).version == 4, "Generated UUID format")

    # Keep timestamp order and equality across SQL and HTTP, including a message's
    # edited_at which is cleared on deletion. Check the wire format independently.
    stamps = sorted(
        {
            datetime.fromisoformat(value)
            for step in steps.values()
            for table in ("messages", "events", "outbox")
            for row in step[table]
            for key, value in row.items()
            if key.endswith("_at") and value is not None
        }
    )

    def replace(value, field="", wire=False):
        if isinstance(value, dict):
            return {k: replace(v, k, wire or k == "body") for k, v in value.items()}
        if isinstance(value, list):
            return [replace(v, wire=wire) for v in value]
        if isinstance(value, str):
            if field.endswith("_at"):
                stamp = datetime.fromisoformat(value)
                if wire:
                    formatted = stamp.astimezone(UTC).isoformat().replace("+00:00", "Z")
                    require(value == formatted, "Response timestamp format")
                require(stamp in stamps, "Response timestamp missing from database")
                return stamps.index(stamp)
            return ids.get(value, value)
        return value

    return replace(steps)


async def replay(http, stack, data):
    headers, chats, _, members = data
    chat = chats[1]  # The fixture's first direct conversation starts empty.
    ios = headers[200] | {"X-Membership-Id": str(members[1, 200])}
    web = {
        "X-SimpleChat-Client": "web",
        "X-Session-Id": headers[201]["X-Session-Id"],
        "X-Membership-Id": str(members[1, 201]),
        "Cookie": "__Host-sc-access=" + headers[201]["Authorization"].removeprefix("Bearer "),
        "Origin": stack.env["SIMPLECHAT_WEB_ORIGIN"],
        "X-CSRF-Protection": "1",
    }
    await stack.databases["identity"].execute(
        "UPDATE sessions SET client='web' WHERE id=$1", web["X-Session-Id"]
    )
    db = stack.databases["chat"]
    steps = {}
    previous = await snapshot(db, chat)
    require(not any(previous.values()), "Expected an empty chat and outbox")

    async def request(name, method, path, actor, body=None, status=200):
        nonlocal previous
        result = await http.request(method, path, headers=actor, json=body)
        require(
            result.status_code == status, f"{name}: expected {status}, got {result.status_code}"
        )
        state = await snapshot(db, chat)
        if status >= 400:
            require(state == previous, f"{name}: rejected request changed the database")
        previous = state
        steps[name] = {
            "status": result.status_code,
            "headers": response_headers(result),
            "body": result.json(),
            **state,
        }
        return steps[name]["body"]

    path = f"/v1/chats/{chat}/messages"
    text = {
        "kind": "text",
        "text": "Привет 👋\r\nHello",
        "client_message_id": str(identifier("text")),
    }
    await request("session", "POST", path, ios | {"Authorization": ""}, text, 401)
    await request("origin", "POST", path, web | {"Origin": "https://invalid.test"}, text, 403)
    await request("csrf", "POST", path, web | {"X-CSRF-Protection": "0"}, text, 403)
    outsider = headers[202] | {"X-Membership-Id": str(members[2, 202])}
    await request("nonmember", "POST", path, outsider, text, 404)
    stale = ios | {"X-Membership-Id": web["X-Membership-Id"]}
    await request("membership", "POST", path, stale, text, 409)
    await request("validation", "POST", path, ios, text | {"extra": True}, 422)

    sent = await request("send", "POST", path, ios, text, 201)
    history = await request("history", "GET", path, ios)
    require(history["items"] == [sent], "Read after commit")
    require(await request("retry", "POST", path, ios, text) == sent, "Retry changed receipt")
    await request("collision", "POST", path, ios, text | {"text": "different"}, 409)
    message = "/v1/messages/" + sent["message_id"]
    edit = {"expected_version": 1, "text": "Changed"}
    await request("forbidden", "PATCH", message, web, edit, 403)
    changed = await request("edit", "PATCH", message, ios, edit)
    conflict = await request("version", "PATCH", message, ios, edit, 409)
    require(conflict["current"] == changed, "Version conflict")
    await request("noop", "PATCH", message, ios, edit | {"expected_version": 2})
    reaction = message + "/reactions/heart"
    await request("react", "PUT", reaction, web)
    await request("react_again", "PUT", reaction, web)
    await request("unreact", "DELETE", reaction, web)
    await request("unreact_again", "DELETE", reaction, web)
    sticker = {"kind": "sticker", "sticker_id": "sun", "client_message_id": str(identifier("sun"))}
    await request("sticker", "POST", path, web, sticker, 201)
    await request("sticker_retry", "POST", path, web, sticker)
    deleted = await request("delete", "DELETE", message, ios)
    await request("delete_again", "DELETE", message, ios)
    require(await request("tombstone", "POST", path, ios, text) == deleted, "Deleted retry")
    await request("deleted_reaction", "PUT", reaction, web, status=409)
    await request("events", "GET", f"/v1/chats/{chat}/events?after=0", ios)

    require(previous["sequence"] == len(previous["events"]) == 6, "Unexpected journal length")
    require(not previous["reactions"], "Reaction remained")
    rows = previous["messages"]
    require(
        [r["client_message_id"] for r in rows]
        == [text["client_message_id"], sticker["client_message_id"]],
        "Client keys changed",
    )
    outbox = previous["outbox"]
    require(all(r["owner"] == "sc_chat" for r in outbox), "Outbox owner")
    require(
        Counter(r["kind"] for r in outbox) == {"chat.changed": 6, "push.message": 2},
        "Outbox counts",
    )
    require(
        [r["payload"] for r in outbox if r["kind"] == "chat.changed"]
        == [{k: e[k] for k in ("seq", "kind", "entity_id")} for e in previous["events"]],
        "Journal and outbox diverged",
    )
    return normalize(steps)


async def collect(read):
    # Reuse fixture.seed's synthetic account, chat and membership IDs. Session
    # tokens, credentials, project names and ports stay random for each run.
    ids = (identifier(str(n)) for n in count())
    with (
        patch.object(fixture, "uuid4", ids.__next__),
        patch.dict(
            os.environ,
            LOAD_CHAT_READ=read,
            LOAD_CHAT_WORKERS="1",
            LOAD_CHAT_SEND_CONCURRENCY="4",
        ),
    ):
        async with (
            fixture.environment(None, inbox_mode="v1") as (db, data, tls, endpoint, stack),
            httpx.AsyncClient(
                base_url="https://" + endpoint,
                verify=tls,
                trust_env=False,
                headers={"Accept-Encoding": "identity"},
                timeout=30,
            ) as http,
        ):
            async with db.transaction():
                # Match publish_batch's per-owner lock. The default READ COMMITTED
                # isolation sees each HTTP commit before the publisher can delete it.
                await db.execute("SELECT pg_advisory_xact_lock(hashtextextended('sc_chat', 70156))")
                steps = await replay(http, stack, data)
            async with asyncio.timeout(240):
                await stack.drain()
            return steps, stack.source, stack.writer_source


async def compare():
    baseline, source, writer = await collect("off")
    reader, common, checked = await collect("both")
    require(source == common and writer == checked, "Backend changed during the comparison")
    require(baseline.keys() == reader.keys(), "Different request collections")
    for name, step in baseline.items():
        for section, value in step.items():
            require(
                json.dumps(value, sort_keys=True)
                == json.dumps(reader[name][section], sort_keys=True),
                f"Mismatch in {name}, {section}",
            )
    # Never export headers, IDs, digests, tokens, payloads or message content.
    last = baseline["events"]
    return {
        "matched": True,
        "backend_sha256": source,
        "chat_write_sha256": writer,
        "chat_write_impl": "go",
        "chat_read_modes": ["off", "both"],
        "requests_per_stack": len(baseline),
        "statuses": Counter(s["status"] for s in baseline.values()),
        "messages": len(last["messages"]),
        "events": len(last["events"]),
        "outbox": Counter(row["kind"] for row in last["outbox"]),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = json.dumps(asyncio.run(compare()), indent=2)
    if args.output:
        args.output.write_text(report + "\n")
    print(report)
