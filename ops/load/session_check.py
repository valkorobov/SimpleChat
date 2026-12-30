"""Exercise Session via Caddy on a new local project, including a C → B → A rollback."""

import argparse
import asyncio
import json
import os
import re
import secrets
import subprocess
from types import SimpleNamespace
from uuid import UUID

import asyncpg
import httpx
import session_metrics
from failures import require, stopped
from fixture import environment
from read_metrics import inspect


async def guard(stack):
    require(
        re.fullmatch("sc-load-[0-9a-f]{16}", stack.name)
        and stack.env.get("COMPOSE_PROJECT_NAME") == stack.name
        and stack.session_mode == "go",
        "Expected an isolated Session project",
    )
    ids = (await stack.compose("ps", "--status", "running", "-q")).splitlines()
    labels = await inspect(
        stack, "inspect", "--format", '{{index .Config.Labels "com.docker.compose.project"}}', *ids
    )
    require(bool(ids) and labels.splitlines() == [stack.name] * len(ids), "Unexpected project")
    db = stack.databases["identity"]
    require(
        await db.fetchval("SELECT count(*) FROM accounts") == 1000
        and await db.fetchval("SELECT count(*) FROM sessions") == 300,
        "Expected fresh synthetic data",
    )


async def registration(stack, api):
    # The fixture already created 1000 synthetic accounts. The operator's
    # demo-invites command needs an issuer when the registry isn't empty.
    db = stack.databases["identity"]
    require(
        await db.execute("UPDATE accounts SET is_admin=true WHERE login='load0000'") == "UPDATE 1",
        "Missing synthetic issuer",
    )
    raw = await stack.compose(
        "exec", "-T", "identity", "python", "-m", "simplechat.cli", "demo-invites"
    )
    username = "smoke_" + secrets.token_hex(6)
    res = await api.post(
        "/v1/registrations",
        json={
            "code": json.loads(raw)["codes"][0],
            "login": "private_" + username,
            "password": secrets.token_urlsafe(24),
            "username": username,
            "display_name": username.title(),
        },
    )
    require(res.status_code == 201, f"Registration failed: {res.status_code}")
    session = res.json()
    return {
        "Authorization": "Bearer " + session["access_token"],
        "X-Session-Id": session["session_id"],
    }


async def reject_unscoped_keys(stack):
    # Read keys inside the isolated container. Neither arguments nor output
    # contain them. Repeated copies of the correct key must also fail.
    await stack.compose(
        "exec",
        "-T",
        "identity",
        "python",
        "-c",
        """
import os, httpx
key = os.environ["SIMPLECHAT_SESSION_INBOX_RPC_KEY"]
shared = os.environ["SIMPLECHAT_INTERNAL_TOKEN"]
with httpx.Client(base_url="http://session:8000",trust_env=False) as api:
    for route, keys in [("resolve", []), ("resolve", [shared]),
                        ("resolve-inbox", [shared]), ("resolve-inbox", [key, key])]:
        res = api.post("/internal/" + route, headers=[("X-Internal-Token", k) for k in keys], json={})
        if res.status_code != 403:
            raise RuntimeError("Unexpected RPC authorization")
""",
    )


async def read(api, headers, expected=200):
    response = await api.get("/v1/chats", headers=headers)
    require(
        response.status_code == expected, f"List: expected {expected}, got {response.status_code}"
    )
    if expected == 401:
        require(response.json()["code"] == "invalid_session", "Wrong session error")
    if expected == 503:
        require(response.json()["code"] == "service_unavailable", "Wrong dependency error")
    if expected == 200:
        return response.json()


async def stats(stack):
    return json.loads(
        await stack.compose(
            "exec",
            "-T",
            "session",
            "wget",
            "-qO-",
            "-T",
            "2",
            "http://127.0.0.1:8000/internal/stats",
        )
    )


async def session_outages(stack, api, stable, revoked, baseline):
    before = await session_metrics.counters(stack)
    async with stopped(stack, "identity"):
        require(await read(api, stable) == baseline, "Inbox still depends on Identity")
        await read(api, revoked, 401)
        after = await session_metrics.counters(stack)
        require(
            after["resolve_inbox"] == before["resolve_inbox"] + 2,
            "Session did not handle both checks during Identity outage",
        )
    print("C passed: Identity offline, Inbox 200 and revoked session 401", flush=True)

    # Hold a read barrier on the disposable fixture only. Start more reads
    # than pool slots, then witness all eight acquired with requests pending.
    # The transaction contains no data changes and always releases the lock.
    before = await stats(stack)
    limit = before["pool"]["max"]
    require(
        limit == stack.session_metadata["session_pool_limits"]["session"] == 8,
        "Unexpected pool budget",
    )
    burst = limit + 4
    db = stack.databases["identity"]
    async with db.transaction():
        await db.execute("SET LOCAL lock_timeout = '2s'")
        await db.execute("LOCK TABLE sessions IN ACCESS EXCLUSIVE MODE")
        async with asyncio.TaskGroup() as jobs:
            for _ in range(burst):
                jobs.create_task(read(api, stable, 503))
            async with asyncio.timeout(3):
                while True:
                    during = await stats(stack)
                    if (
                        during["pool"]["acquired"] == limit
                        and during["resolve_inbox"] - before["resolve_inbox"] >= burst
                    ):
                        break
                    await asyncio.sleep(0.05)
    require(await read(api, stable) == baseline, "Session pool did not recover")
    await read(api, revoked, 401)
    print(f"C passed: {burst} reads, {limit} pool slots occupied, all 503 then 200/401", flush=True)

    async with stopped(stack, "db"):
        await read(api, stable, 503)
    require(await read(api, stable) == baseline, "List changed after PostgreSQL restart")
    await read(api, revoked, 401)
    print("C passed: PostgreSQL offline 503 then 200/401 after restart", flush=True)


async def verify_retirement(stack):
    # The test database was restarted. Its ephemeral port can change.
    db = await asyncpg.connect(
        host="127.0.0.1",
        port=await stack.port("db", 5432),
        user="simplechat",
        password=stack.env["LOAD_DB_PASSWORD"],
        database="identity_db",
    )
    try:
        require(
            await db.fetchval("""SELECT NOT rolcanlogin AND NOT has_database_privilege(
                'sc_session', 'identity_db', 'CONNECT') AND NOT has_any_column_privilege(
                'sc_session','sessions','SELECT,UPDATE') FROM pg_roles WHERE rolname='sc_session'"""),
            "Session role still enabled",
        )
    finally:
        await db.close()


async def recreate(stack, *services):
    await stack.compose(
        "up", "-d", "--wait", "--wait-timeout", "120", "--no-deps", "--force-recreate", *services
    )


async def check_owners(stack, go_clients):
    # Select only the owner variable, never export the container environment.
    clients = session_metrics.CLIENTS
    ids = (await stack.compose("ps", "--status", "running", "-q", *clients)).splitlines()
    require(len(ids) == len(clients), "Missing Session client")
    template = (
        '{{index .Config.Labels "com.docker.compose.service"}}'
        '{{range .Config.Env}}{{if eq (index (split . "=") 0) "SIMPLECHAT_SESSION_OWNER"}}'
        " {{.}}{{end}}{{end}}"
    )
    rows = await inspect(stack, "inspect", "--format", template, *ids)
    expected = {
        f"{name} SIMPLECHAT_SESSION_OWNER={'session' if name in go_clients else 'identity'}"
        for name in clients
    }
    require(set(rows.splitlines()) == expected, "Unexpected per-client Session routing")


async def staged_rollout(stack, api, stable, baseline, direct_chat):
    # Keep both providers alive. Use the same stats reader as the benchmark
    # without changing the project's actual mode to query Identity.
    identity = SimpleNamespace(session_mode="combined", compose=stack.compose)
    clients = set(session_metrics.CLIENTS)
    owners = clients
    # Keep the optional Session profile enabled throughout, as ./simplechat does.
    # Pin clients that have not yet moved to the legacy resolver.
    overrides = {
        client: f"SIMPLECHAT_{client.replace('-', '_').upper()}_SESSION_OWNER" for client in clients
    }

    async def counts():
        return await asyncio.gather(
            session_metrics.counters(stack), session_metrics.counters(identity)
        )

    for selected in (
        set(),
        {"inbox"},
        {"inbox", "chat-read", "chat-write", "file-delivery"},
        clients,
    ):
        changed = sorted(owners ^ selected)
        for name in owners - selected:
            stack.env[overrides[name]] = "identity"
        for name in selected - owners:
            del stack.env[overrides[name]]
        await recreate(stack, *changed)
        await check_owners(stack, selected)
        before = await counts()
        require(await read(api, stable) == baseline, "List changed during staged rollout")
        history = await api.get(f"/v1/chats/{direct_chat}/messages?limit=1", headers=stable)
        require(
            history.status_code == 200 and len(history.json()["items"]) == 1,
            "Chat Read failed during staged rollout",
        )
        for provider, previous, current in zip(
            ("session", "identity"), before, await counts(), strict=True
        ):
            for operation, client in (("resolve_inbox", "inbox"), ("resolve", "chat-read")):
                routed = (client in selected) == (provider == "session")
                require(
                    current[operation] - previous[operation] == int(routed),
                    f"Unexpected {provider} count for {operation} during rollout",
                )
        owners = selected
        print(
            f"Rollout passed: {len(owners)}/{len(clients)} on Session, list and history", flush=True
        )


def local_only():
    # An explicit context takes precedence over DOCKER_HOST.
    local = os.environ.get("DOCKER_HOST")
    if not local or os.environ.get("DOCKER_CONTEXT"):
        local = subprocess.check_output(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], text=True
        ).strip()
    require(local.startswith("unix://") and not os.getenv("SSH_CONNECTION"), "Local Docker only")


async def check():
    await asyncio.to_thread(local_only)
    os.environ.update(
        LOAD_SESSION="go",
        LOAD_CHAT_READ="both",
        LOAD_SESSION_WORKLOAD="standard",
        LOAD_CHAT_WORKERS="1",
        LOAD_CHAT_SEND_CONCURRENCY="4",
    )
    async with (
        environment(None, inbox_mode="v1") as (_, data, tls, endpoint, stack),
        httpx.AsyncClient(
            base_url="https://" + endpoint,
            verify=tls,
            timeout=15,
            trust_env=False,
            headers={"X-SimpleChat-Client": "ios"},
        ) as api,
    ):
        await guard(stack)
        await reject_unscoped_keys(stack)
        db = stack.databases["identity"]
        auth = await registration(stack, api)
        sid = UUID(auth["X-Session-Id"])
        await db.execute(
            "UPDATE sessions SET last_user_activity_at=now()-interval '2 minutes' WHERE id=$1", sid
        )
        before = await session_metrics.counters(stack)
        await read(api, auth | {"X-User-Activity": "1"})
        after = await session_metrics.counters(stack)
        require(
            after["resolve_inbox"] == before["resolve_inbox"] + 1
            and after["updated"] == before["updated"] + 1
            and await db.fetchval(
                "SELECT last_user_activity_at > now()-interval '1 minute' FROM sessions WHERE id=$1",
                sid,
            ),
            "Missing Session touch or repeated resolve",
        )
        stable = data[0][200]
        baseline = await read(api, stable)
        async with stopped(stack, "session"):
            await read(api, auth, 503)
        await read(api, auth)
        require(
            (await api.delete(f"/v1/sessions/{sid}", headers=auth)).status_code == 204,
            "Logout failed",
        )
        await read(api, auth, 401)
        print(
            "C passed: registration, activity, key scopes, 503, restart and revocation", flush=True
        )
        await session_outages(stack, api, stable, auth, baseline)
        # Chats 1–50 are empty. The next 199 contain one message for user 200.
        await staged_rollout(stack, api, stable, baseline, data[1][51])

        # First drain clients while Go is still running. Check one real
        # request and confirm the Session counters stop moving.
        stack.env["SIMPLECHAT_SESSION_OWNER"] = "identity"
        await recreate(stack, *session_metrics.CLIENTS)
        before = await session_metrics.counters(stack)
        require(await read(api, stable) == baseline, "List changed during switch to B")
        await read(api, auth, 401)
        require(await session_metrics.counters(stack) == before, "Session still in use")
        await stack.compose("stop", "session")
        await stack.compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "migrate",
            "python",
            "-m",
            "simplechat.bootstrap.databases",
            "--retire-session",
        )
        await verify_retirement(stack)
        stack.env["SIMPLECHAT_IDENTITY_POOL_SIZE"] = "15"
        await recreate(stack, "identity")
        for mode in ("combined", "split"):
            stack.session_mode = mode
            if mode == "split":
                stack.env["SIMPLECHAT_INBOX_SESSION_MODE"] = "split"
                await recreate(stack, "inbox")
            await session_metrics.verify(stack)
            before = await session_metrics.counters(stack)
            require(await read(api, stable) == baseline, "List changed on rollback")
            after = await session_metrics.counters(stack)
            for name in ("resolve", "security_preview", "resolve_inbox"):
                expected = int((mode == "combined") == (name == "resolve_inbox"))
                require(after[name] - before[name] == expected, f"Wrong RPC count: {mode}/{name}")
            await read(api, auth, 401)
            print(f"Identity {mode} passed with retired Session role", flush=True)


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    asyncio.run(check())
