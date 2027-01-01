"""Profile reads and recovery drill for the disposable 1,000-account fixture."""

import asyncio
import re
from time import perf_counter as clock
from uuid import UUID

from reads import require

# The last authenticated fixture account belongs to a single empty private chat.
# Avoid the group owner (100,000 messages) and user 200 (200 chats).
PROBE = 299
LOGIN = f"load{PROBE:04}"


def expected(profiles, name):
    # The fixture sets display_name = username when seeding Identity.
    return {"account_id": profiles[name], "username": name, "display_name": name}


async def reads(load, profiles, seconds):
    """Alternate two open-loop streams, each with a 250 ms period."""
    begin = load.traffic.begin
    starts = []

    async def read(index, deadline):
        i, me = divmod(index, 2)
        actor = i % len(load.headers)
        # A handler accidentally returning /me for every lookup must fail.
        subject = actor if me else (i + len(load.headers)) % len(profiles)
        name = f"load{subject:04}"
        path = "/me" if me else "/profiles/by-username/@" + name.upper()
        start = clock()
        starts.append(int(start - begin))
        load.metrics["schedule"].append(start - deadline)
        method = "me" if me else "search"
        load.metrics[method + "_schedule"].append(max(0, start - deadline))
        row = await load.api(actor, path, label=method)
        if row != expected(profiles, name):
            load.errors["wrong_profile"] += 1

    async with asyncio.TaskGroup() as jobs:
        for i in range(8 * seconds):
            deadline = begin + i / 8
            await asyncio.sleep(max(0, deadline - clock()))
            jobs.create_task(read(i, deadline))
        await asyncio.sleep(max(0, begin + seconds - clock()))
    if any(starts.count(s) != 8 for s in range(seconds)):
        load.errors["uneven_read_rate"] += 1
    for label in ("me", "search"):
        if len(load.traffic.durations[label + " 200"]) != seconds * 4:
            load.errors["incomplete_" + label] += 1
    load.metrics["elapsed"].append(clock() - begin)


async def _edit(stack, uid, name):
    # Use the normal identity triggers as sc_identity, with the synthetic
    # login and previous username as preconditions. Never touch the live app.
    require(
        re.fullmatch(r"sc-load-[0-9a-f]{16}", stack.name)
        and stack.env.get("COMPOSE_PROJECT_NAME") == stack.name
        and stack.profile_owner == "identity",
        "Expected an isolated Identity experiment",
    )
    db = stack.databases["identity"]
    async with db.transaction():
        await db.execute("SET LOCAL ROLE sc_identity")
        await db.execute("SET LOCAL simplechat.service = 'identity'")
        version = await db.fetchval(
            """
            UPDATE profiles SET username=$2::text, username_changed_at=CASE
                WHEN username<>$2::text THEN clock_timestamp() ELSE username_changed_at END
            WHERE account_id=$1 AND username=$3 AND EXISTS (
                SELECT 1 FROM accounts WHERE id=$1 AND login=$3)
            RETURNING profile_version
        """,
            uid,
            name,
            LOGIN,
        )
        event = await db.fetchval(
            """
            SELECT event_id FROM service_outbox
            WHERE key=$1 AND kind='profile.changed' AND topic='identity.events.v1'
              AND payload->>'username'=$2 AND (payload->>'profile_version')::bigint=$3
        """,
            uid,
            name,
            version,
        )
        require(event and version, "Synthetic Profile event missing")
    return event, version


async def _await_projection(stack, uid, name, event, version):
    sql = """
        SELECT EXISTS (
            SELECT FROM public_profiles WHERE account_id=$1 AND username=$2 AND profile_version=$3
        ) AND EXISTS (
            SELECT FROM service_inbox WHERE consumer='profile.directory.v1' AND event_id=$4
        )
    """
    async with asyncio.timeout(90):
        while not await stack.databases["profile"].fetchval(sql, uid, name, version, event):  # noqa: ASYNC110 - external consumer
            await asyncio.sleep(0.2)


async def warmup(stack, http, headers, profiles, report, *, background, stop):
    require(
        (not background and not stop) or (background and stack.profile_owner == "identity"),
        "Background comparison requires direct Identity",
    )
    for path in ("/v1/me", "/v1/profiles/by-username/@" + LOGIN.upper()):
        response = await http.get(path, headers=headers[PROBE])
        require(
            response.status_code == 200 and response.json() == expected(profiles, LOGIN),
            "Profile read failed before load",
        )
    report["profile_background_pair"] = background
    report["profile_stopped"] = stop
    if background:
        # Prime the same committed offset in both runs. The profile keeps its
        # name and gets a new version, so all measured reads stay identical.
        uid = UUID(profiles[LOGIN])
        event, version = await _edit(stack, uid, LOGIN)
        await _await_projection(stack, uid, LOGIN, event, version)
        async with asyncio.timeout(240):
            before = await stack.drain()
        require(before["inbox"] == 1, "Missing initial profile event in Notifications")
    if stop:
        await stack.compose("stop", "profile")
        require(
            not await stack.compose("ps", "--status", "running", "-q", "profile"),
            "Profile still running",
        )


async def restore(stack, http, headers, profiles, report):
    uid = UUID(profiles[LOGIN])
    name = f"renamed{PROBE:04}"
    event, version = await _edit(stack, uid, name)
    card = expected(profiles, LOGIN) | {"username": name}
    for path in ("/v1/me", "/v1/profiles/by-username/" + name):
        response = await http.get(path, headers=headers[PROBE])
        require(
            response.status_code == 200 and response.json() == card,
            "Stale profile after edit",
        )
    old = await http.get("/v1/profiles/by-username/" + LOGIN, headers=headers[PROBE])
    require(
        old.status_code == 404 and old.json()["code"] == "profile_not_found",
        "Stale name",
    )
    db = stack.databases["identity"]
    async with asyncio.timeout(60):
        while await db.fetchval(  # noqa: ASYNC110 - external publisher
            "SELECT EXISTS (SELECT FROM service_outbox WHERE event_id=$1)", event
        ):
            await asyncio.sleep(0.2)
    group = "profile.directory.v1"
    desc = await stack.compose(
        "exec",
        "-T",
        "kafka",
        "/opt/kafka/bin/kafka-consumer-groups.sh",
        "--bootstrap-server",
        "kafka:9092",
        "--group",
        group,
        "--describe",
    )
    lags = [
        int(row[5])
        for line in desc.splitlines()
        if len(row := line.split()) >= 7
        and row[:2] == [group, "identity.events.v1"]
        and row[5].isdecimal()
    ]
    require(sum(lags) == 1, "Expected exactly one pending Profile event")
    begin = clock()
    await stack.compose("up", "-d", "--no-deps", "--no-build", "profile")
    await _await_projection(stack, uid, name, event, version)
    report["profile_recovery"] = {
        "lag": sum(lags),
        "recovered_ms": round((clock() - begin) * 1000, 3),
    }
