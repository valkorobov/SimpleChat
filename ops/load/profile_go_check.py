"""Verify Go Profile with both session owners and the direct Identity fallback."""

import argparse
import asyncio
import json
import os
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import session_metrics
from chat_write_parity import response_headers
from failures import recreate_peer, require, stopped, until
from fixture import environment
from reads import directory, verify_directory
from session_check import guard

ME = "/v1/me"
LOOKUP = "/v1/profiles/by-username/"
GROUP = "profile.directory.v1"


async def get(api, path, headers, status):
    r = await api.get(path, headers=headers)
    require(r.status_code == status, f"Expected {status}, got {r.status_code}")
    return r.json()


async def sample(stack, api, headers, resolver, index):
    ios, web = headers[2], headers[0]
    cases = [
        (ME, ios, 200),
        (ME, web, 200),
        (LOOKUP + "@LOAD0009", web, 200),
        (LOOKUP + "load0001", ios, 200),
        (LOOKUP + "avatar", web, 404),
        (LOOKUP + "a" * 4, web, 404),
        (LOOKUP + "a" * 32, ios, 404),
        (LOOKUP + "a" * 33, ios, 422),
        (LOOKUP + "abc", web, 422),
        (LOOKUP + "@@load0009", web, 422),
        (LOOKUP + "почта", ios, 422),
        (ME, web | {"Origin": "https://invalid.test"}, 403),
        (ME, ios | {"Authorization": "Bearer invalid"}, 401),
        (ME, ios | {"X-Session-Id": str(uuid4())}, 401),
        (ME, {k: v for k, v in ios.items() if k != "X-Session-Id"}, 400),
        (ME, [*ios.items(), ("X-Session-Id", ios["X-Session-Id"])], 401),
    ]
    db = stack.databases["identity"]
    sid = UUID(ios["X-Session-Id"])
    old = await db.fetchval(
        """UPDATE sessions SET last_user_activity_at=now()-interval '10 minutes',
        created_at=now()-interval '15 minutes' WHERE id=$1 RETURNING last_user_activity_at""",
        sid,
    )
    before = await session_metrics.counters(stack)
    out = []
    for i, (path, actor, status) in enumerate(cases):
        response = await api.get(path, headers=actor)
        require(
            response.status_code == status,
            f"case {i}: expected {status}, got {response.status_code}",
        )
        if status == 200:
            require(
                set(response.json()) == {"account_id", "username", "display_name"},
                "Private fields",
            )
        out.append([status, response_headers(response), response.json()])
        if i == 3:
            delta = session_metrics.delta(before, await session_metrics.counters(stack))
            if resolver == "local":
                require(
                    delta["profile_me"] == delta["profile_search"] == 2
                    and not delta["profile_lookup"],
                    "Identity route not active",
                )
            else:
                key = "identity_resolve" if resolver == "identity" else "resolve"
                require(
                    delta["profile_lookup"] == 4 and delta[key] == 4,
                    "Unexpected Profile path",
                )
    activity = "SELECT last_user_activity_at FROM sessions WHERE id=$1"
    require(await db.fetchval(activity, sid) == old, "Passive request changed activity")
    await get(api, ME, ios | {"X-User-Activity": "1"}, 200)
    require(await db.fetchval(activity, sid) > old, "Session not touched")
    # Each route gets a distinct Web/iOS pair in the isolated fixture.
    web, ios = headers[40 + index * 4], headers[42 + index * 4]
    for session in (web, ios):
        await get(api, ME, session, 200)
    async with db.transaction():
        await db.execute(
            "UPDATE sessions SET revoked_at=now() WHERE id=$1",
            UUID(web["X-Session-Id"]),
        )
        await db.execute(
            "UPDATE sessions SET access_expires_at=now() WHERE id=$1",
            UUID(ios["X-Session-Id"]),
        )
    for session in (web, ios):
        denial = await get(api, ME, session, 401)
        require(denial.get("code") == "invalid_session", "Wrong session denial")
    for attempt in range(45):
        response = await api.get(LOOKUP + "load0001", headers=headers[70])
        if response.status_code == 429:
            require(
                attempt >= 30
                and int(response.headers["retry-after"]) > 0
                and response.json() == {"code": "rate_limited"},
                "Unexpected throttle",
            )
            break
        require(response.status_code == 200, "Lookup failed before account limit")
    else:
        raise RuntimeError("Account limit was not enforced")
    await get(api, LOOKUP + "load0001", headers[71], 200)
    return out


async def edit(api, headers, **values):
    profile = await get(api, ME + "/profile", headers, 200)
    response = await api.patch(
        ME + "/profile",
        headers=headers,
        json={"expected_version": profile["profile_version"], **values},
    )
    require(response.status_code == 200, f"Edit returned {response.status_code}")
    return response.json()


async def change_owner(stack, api, headers):
    # Both edits must be visible even when the Kafka projection is behind.
    async with stopped(stack, "kafka"):
        updated = await edit(api, headers[20], username="new_name_20")
        require(
            (await get(api, ME, headers[20], 200))["username"] == updated["username"],
            "Stale me",
        )
        await get(api, LOOKUP + "load0020", headers[21], 404)
        # Simulate the end of the reservation in this synthetic fixture.
        await stack.databases["identity"].execute("""UPDATE username_claims SET available_at=now()
            WHERE username='load0020' AND available_at IS NOT NULL""")
        new = await edit(api, headers[21], username="load0020")
        found = await get(api, LOOKUP + "@LOAD0020", headers[22], 200)
        require(found["account_id"] == new["account_id"], "Wrong owner after reassignment")
    await until(
        lambda: stack.databases["profile"].fetchval(
            "SELECT count(*)=1 FROM public_profiles WHERE username='load0020' AND account_id=$1",
            UUID(new["account_id"]),
        )
    )
    async with stopped(stack, "identity"):
        await get(api, LOOKUP + "load0020", headers[22], 503)
    await get(api, LOOKUP + "load0020", headers[22], 200)


# Read only the coordinates of the matching envelope. Never return the encrypted record.
FIND_LETTER = """
import asyncio,json,os,sys
from aiokafka import AIOKafkaConsumer
from simplechat.bootstrap.dead_letters import Letter,TOPIC
async def inspect():
    async with AIOKafkaConsumer(TOPIC,bootstrap_servers=os.environ["SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS"],
           group_id=None,enable_auto_commit=False,auto_offset_reset="earliest") as consumer:
        async with asyncio.timeout(45):
            async for r in consumer:
                source=Letter.model_validate_json(r.value).source
                if source.group=="profile.directory.v1":
                    assert source.attempts==3 and source.reason=="handler_failed"
                    assert sys.argv[1].encode() not in r.value
                    print(json.dumps([r.partition,r.offset]))
                    return
asyncio.run(inspect())
"""


async def quarantine(stack, api, headers, index):
    # Force exactly one profile update to fail in this database only.
    db = stack.databases["profile"]
    marker = "test_" + uuid4().hex
    await db.execute(
        f"ALTER TABLE public_profiles ADD CONSTRAINT fixture_block CHECK(display_name<>'{marker}')"
    )
    try:
        # Keep the original event ID even if the publisher is very fast.
        async with stopped(stack, "kafka"):
            await edit(api, headers[index], display_name=marker)
            event = await stack.databases["identity"].fetchval(
                "SELECT event_id FROM service_outbox WHERE kind='profile.changed' AND payload->>'display_name'=$1",
                marker,
            )
            require(event, "Missing outbox record")
        position = json.loads(
            await stack.compose(
                "exec",
                "-T",
                "chat",
                "python",
                "-c",
                FIND_LETTER,
                marker,
            )
        )
        require(not await applied(db, event), "Partial update before quarantine")
    finally:
        await db.execute("ALTER TABLE public_profiles DROP CONSTRAINT fixture_block")
    return event, position


async def applied(db, event):
    return await db.fetchval(
        "SELECT 1 FROM service_inbox WHERE consumer=$1 AND event_id=$2", GROUP, event
    )


async def replay(stack, job):
    event, pos = job
    db = stack.databases["profile"]
    for action in ("show", "replay", "replay"):
        output = await stack.compose(
            "exec", "-T", "profile", "/usr/local/bin/profile", "dlq", action, GROUP, *map(str, pos)
        )
        require(
            json.loads(output.splitlines()[0])["action"] == action and str(event) not in output,
            "Invalid DLQ output",
        )
        require(
            bool(await applied(db, event)) == (action == "replay"),
            "Unexpected replay result",
        )


async def check_routes(stack, service):
    # Probe the next owner on its private port before repointing Caddy.
    for path in (ME, LOOKUP + "avatar"):
        code = await stack.compose(
            "exec",
            "-T",
            "identity",
            "curl",
            "-q",
            "--noproxy",
            "*",
            "-sS",
            "--max-time",
            "5",
            "-o",
            "/dev/null",
            "-w",
            "%{http_code}",
            "-H",
            "X-SimpleChat-Client: ios",
            "-H",
            "X-Session-Id: 00000000-0000-0000-0000-000000000001",
            "http://" + service + ":8000" + path,
        )
        require(code == "401", "Unexpected direct Profile handler")


async def compare(stack, api, data):
    await guard(stack)
    headers = data[0]
    await session_metrics.activity_fixture(stack, api, headers)
    for actor in headers:
        actor.pop("X-User-Activity", None)
    await directory(stack, api, headers)
    stack.env.update(SIMPLECHAT_PROFILE_EDIT="1", SIMPLECHAT_USERNAME_CHANGE="1")
    await recreate_peer(stack, "identity")
    await stack.verify_image("profile")
    reference = await sample(stack, api, headers, "session", 0)
    await change_owner(stack, api, headers)
    letter = await quarantine(stack, api, headers, 30)

    # An edit can commit while Profile is being replaced. The new Go process
    # must resume the group and be able to replay the previous one's letter.
    await stack.compose("stop", "profile")
    committed = await edit(api, headers[25], display_name="While switching")
    stack.env["SIMPLECHAT_PROFILE_SESSION_OWNER"] = "identity"
    await recreate_peer(stack, "profile")
    await stack.verify_image("profile")
    await replay(stack, letter)
    found = await get(api, ME, headers[25], 200)
    require(found == {k: committed[k] for k in found}, "Edit lost during restart")
    require(
        await sample(stack, api, headers, "identity", 1) == reference,
        "Session owner changed the Profile response",
    )

    stack.env["SIMPLECHAT_PROFILE_OWNER"] = "identity"
    await recreate_peer(stack, "identity")
    await check_routes(stack, "identity")
    await recreate_peer(stack, "api")
    async with stopped(stack, "profile"):
        require(
            await sample(stack, api, headers, "local", 2) == reference,
            "Direct Identity response mismatch",
        )
    stack.env["SIMPLECHAT_PROFILE_SESSION_OWNER"] = "session"
    await recreate_peer(stack, "profile")
    await check_routes(stack, "profile")
    stack.env["SIMPLECHAT_PROFILE_OWNER"] = "profile"
    await recreate_peer(stack, "api")
    await recreate_peer(stack, "identity")
    await stack.verify_image("profile")
    require(await get(api, ME, headers[2], 200) == reference[0][2], "Rollback mismatch")
    async with asyncio.timeout(180):
        await stack.drain()
    await verify_directory(stack)
    await guard(stack)
    return {
        "directory_rows": 1000,
        "routes": [["profile", "session"], ["profile", "identity"], ["identity", "local"]],
        "cases_per_route": len(reference),
        "reassignment": True,
        "replay_after_restart": True,
        "rollback": True,
    }


async def check():
    with patch.dict(
        os.environ,
        LOAD_SESSION="go",
        LOAD_PROFILE_OWNER="profile",
        LOAD_INBOX_IMPL="go",
        LOAD_CHAT_READ="both",
        LOAD_PROFILE_SESSION_OWNER="session",
    ):
        async with (
            environment(None, inbox_mode="v1") as (_, data, tls, endpoint, stack),
            httpx.AsyncClient(
                base_url="https://" + endpoint,
                verify=tls,
                timeout=15,
                trust_env=False,
                headers={"Accept-Encoding": "identity"},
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
