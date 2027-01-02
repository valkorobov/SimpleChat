"""Session pilot controls and observations. Only runs on a disposable project."""

import asyncio
import json
import os
import re
import secrets
from pathlib import Path
from uuid import UUID

import httpx
from read_metrics import inspect

CLIENTS = (
    "chat",
    "chat-read",
    "chat-write",
    "profile",
    "presence",
    "notifications",
    "calls",
    "file-delivery",
    "inbox",
)
COUNTERS = ("resolve", "resolve_inbox", "security_preview", "updated")
PROFILE_COUNTERS = ("profile_lookup", "profile_export", "profile_me", "profile_search")


def configure(stack):
    # WSS always needs Go Session, regardless of the HTTP session routing under test.
    stack.session_mode = mode = os.getenv("LOAD_SESSION")
    stack.session_workload = os.getenv("LOAD_SESSION_WORKLOAD", "standard")
    stack.session_metadata = {}
    for client in (*CLIENTS, "realtime"):
        key = client.replace("-", "_").upper()
        stack.env[f"SIMPLECHAT_SESSION_{key}_RPC_KEY"] = secrets.token_hex(32)
    stack.env.update(
        SIMPLECHAT_SESSION_PASSWORD=secrets.token_hex(32),
        SIMPLECHAT_SESSION_OWNER="session" if mode == "go" else "identity",
        SIMPLECHAT_INBOX_SESSION_MODE="split" if mode in (None, "split") else "combined",
        SIMPLECHAT_IDENTITY_POOL_SIZE="7",
        SIMPLECHAT_SESSION_POOL_SIZE="8",
    )
    if mode is None and stack.session_workload == "standard":
        return
    if mode not in ("split", "combined", "go"):
        raise ValueError("LOAD_SESSION must be split, combined or go")
    if stack.session_workload not in ("standard", "activity"):
        raise ValueError("LOAD_SESSION_WORKLOAD must be standard or activity")
    stack.command += ["-f", str(Path(__file__).with_name("session-stats.yaml"))]
    stack.session_metadata = {
        "session": mode,
        "session_workload": stack.session_workload,
        "session_pool_limits": {"identity": 7, "session": 8},
        "session_image": None,
        "session_binary_sha256": None,
        "session_sha256": None,
    }


# Limit inspect to the five non-secret settings under test. Never copy a
# container environment, DSN or credential into the benchmark output.
_INSPECT = """{{index .Config.Labels "com.docker.compose.service"}} {{.Image}} {{.Path}}
{{- range .Config.Env}}
  {{- $key := index (split . "=") 0}}
  {{- if or (eq $key "SIMPLECHAT_SESSION_OWNER") (eq $key "SIMPLECHAT_IDENTITY_POOL_SIZE") (eq $key "SIMPLECHAT_SESSION_POOL_SIZE") (eq $key "SIMPLECHAT_INBOX_SESSION_MODE") (eq $key "SIMPLECHAT_SESSION_STATS")}} {{.}}{{end}}
{{- end}}"""


async def verify(stack):
    from fixture import source_digest

    ids = await stack.compose("ps", "--status", "running", "-q")
    rows = (await inspect(stack, "inspect", "--format", _INSPECT, *ids.split())).splitlines()
    actual = {}
    for row in rows:
        role, image, path, *settings = row.split()
        if role in actual:
            raise RuntimeError("Unexpected replica in Session benchmark")
        actual[role] = (image, path, dict(field.split("=", 1) for field in settings))
    if "session" not in actual:
        raise RuntimeError("Unexpected Session process configuration")
    for role, key in [
        *(
            (client, "SESSION_OWNER")
            for client in CLIENTS
            if client != "chat-read" or stack.read_mode != "off"
        ),
        ("inbox", "INBOX_SESSION_MODE"),
        ("identity", "IDENTITY_POOL_SIZE"),
        ("session", "SESSION_POOL_SIZE"),
    ]:
        variable = "SIMPLECHAT_" + key
        expected = stack.env[variable]
        if role in ("profile", "presence"):
            expected = stack.env.get(f"SIMPLECHAT_{role.upper()}_SESSION_OWNER", expected)
        if role not in actual or actual[role][2].get(variable) != expected:
            raise RuntimeError(f"Unexpected {key} in {role}")
    if actual["identity"][2].get("SIMPLECHAT_SESSION_STATS") != "1":
        raise RuntimeError("Missing pilot counters")
    stack.session_metadata["identity_image"] = actual["identity"][0]
    image, path, _ = actual["session"]
    expected = await inspect(
        stack, "image", "inspect", "--format", "{{.Id}}", f"{stack.name}-session-go:local"
    )
    if image != expected or path != "/usr/local/bin/session":
        raise RuntimeError("Unexpected Session implementation")
    binary = (await stack.compose("exec", "-T", "session", "sha256sum", path)).split()[0]
    if not re.fullmatch("[0-9a-f]{64}", binary):
        raise RuntimeError("Missing Session binary hash")
    files = []
    for package in (stack.backend / "session-go", stack.backend / "chat-read-go"):
        files.extend([package / "go.mod", package / "go.sum", *package.rglob("*.sql")])
        files.extend(p for p in package.rglob("*.go") if not p.name.endswith("_test.go"))
    stack.session_metadata.update(
        session_image=image,
        session_sha256=source_digest(files, stack.backend),
        session_binary_sha256=binary,
    )


async def counters(stack):
    profile = getattr(stack, "profile_owner", None)
    values = {}
    if stack.session_mode == "go":
        raw = await stack.compose(
            "exec",
            "-T",
            "session",
            "wget",
            "-qO-",
            "-T",
            "5",
            "http://127.0.0.1:8000/internal/stats",
        )
        values = json.loads(raw)
        values.setdefault("security_preview", 0)
    if stack.session_mode != "go" or profile:
        raw = await stack.compose(
            "exec",
            "-T",
            "identity",
            "sh",
            "-ec",
            'printf "X-Internal-Token: %s\\n" "$SIMPLECHAT_INTERNAL_TOKEN" | '
            'curl -q --noproxy "*" -fsS --max-time 5 -H @- '
            "http://127.0.0.1:8000/internal/stats",
        )
        identity = json.loads(raw)
        if stack.session_mode != "go":
            values = identity
        if profile:
            values.update({k: identity.get(k) for k in PROFILE_COUNTERS})
            values["identity_resolve"] = identity.get("resolve")
    keys = COUNTERS + ((*PROFILE_COUNTERS, "identity_resolve") if profile else ())
    if any(type(values.get(name)) is not int or values[name] < 0 for name in keys):
        raise RuntimeError("Invalid Session counters")
    return {name: values[name] for name in keys}


# Cumulative integers only. Keep the allow-list independent of the endpoints
# so adding a new field cannot leak data into a published benchmark.
ACTIVE_COUNTERS = (
    "active",
    "active_ids",
    "active_results",
    "active_failures",
    "active_pool_us",
    "active_rpc_us",
)
CONSUME_COUNTERS = ("consume", "consume_results", "consume_failures", "consume_rpc_us")
RESOLVER_COUNTERS = (*ACTIVE_COUNTERS, "resolve", "resolve_inbox", "updated")
REALTIME_COUNTERS = (
    *ACTIVE_COUNTERS,
    *CONSUME_COUNTERS,
    "active_checks",
    "active_retries",
    "active_batch_us",
    "consume_pool_us",
    "readers",
    "readers_checks",
    "readers_results",
    "readers_failures",
    "readers_retries",
    "readers_batch_us",
    "readers_rpc_us",
    "readers_pool_us",
    "opened",
    "closed",
    "lost",
    "ping",
    "pong",
    "enqueued",
    "merged",
    "dequeued",
    "sent",
    "overflow",
    "queue_max",
    "queue_us",
    "close_1008",
    "close_1013",
    "presence_connect",
    "presence_renew",
    "presence_disconnect",
    "presence_failed",
    "presence_requested",
    "presence_renewed",
)


async def realtime_counters(stack):
    if not stack.name.startswith("sc-load-") or not stack.realtime_probe:
        raise RuntimeError("Expected disposable Realtime fixture")
    fields = {
        "realtime": REALTIME_COUNTERS,
        "identity": ("resolve", "resolve_inbox", "updated", *CONSUME_COUNTERS),
        "session": RESOLVER_COUNTERS,
    }
    # Discover mapped ports once per verified deployment, not inside every
    # measurement. A restart may re-create Realtime with a new loopback port.
    metadata = stack.realtime_metadata
    cached = getattr(stack, "_realtime_stats_ports", None)
    if cached is None or cached[0] is not metadata:
        ports = await asyncio.gather(*(stack.port(role, 8000) for role in fields))
        stack._realtime_stats_ports = metadata, dict(zip(fields, ports, strict=True))
    _, targets = stack._realtime_stats_ports

    async def sample(role):
        headers = (
            {}
            if role == "session"
            else {"X-Internal-Token": stack.env["SIMPLECHAT_INTERNAL_TOKEN"]}
        )
        # The token never leaves loopback, including on redirects.
        response = await http.get(
            f"http://127.0.0.1:{targets[role]}/internal/stats", headers=headers
        )
        row = response.raise_for_status().json()
        if not isinstance(row, dict) or any(
            type(row.get(k)) is not int or row[k] < 0 for k in fields[role]
        ):
            raise RuntimeError(f"Invalid {role} pilot counters")
        return {f"{role}_{k}": row[k] for k in fields[role]}

    async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
        results = await asyncio.gather(*(sample(role) for role in fields))
    return {key: value for result in results for key, value in result.items()}


def check_realtime_routing(counts):
    if counts.get("identity_active", 0):
        raise RuntimeError("Unexpected active requests at Identity")
    # Windows can cut through in-flight calls. Preserve signed discrepancies
    # for correlation with timeouts, retries and cancelled checks.
    return {
        "active": counts["realtime_active"] - counts["session_active"],
        "active_ids": counts["realtime_active_ids"] - counts["session_active_ids"],
        "active_results": counts["realtime_active_results"] - counts["session_active_results"],
        "consume": counts["realtime_consume"] - counts["identity_consume"],
        "consume_results": counts["realtime_consume_results"] - counts["identity_consume_results"],
    }


def delta(before, after):
    if before.keys() != after.keys():
        raise RuntimeError("Session observer changed between samples")
    result = {name: after[name] - before[name] for name in before}
    if min(result.values()) < 0:
        raise RuntimeError("Session counters changed or reset")
    if "realtime_queue_max" in result:
        result["realtime_queue_max"] = after["realtime_queue_max"]  # Process high-water mark.
    return result


def check_routing(mode, counts, operations, *, profile_owner=None, profile_session_owner=None):
    # Every acknowledged operation reached the resolver at least once.
    # Retries may increase this count and are retained in the report.
    def successful(operation, status=None):
        rows = operations.get(operation, {})
        allowed = {status} if status else {"200", "201"}
        return sum(n for code, n in rows.items() if str(code) in allowed)

    lists = successful("list")
    checks = sum(successful(op) for op in ("send", "retry", "history"))
    me, search = successful("me"), successful("search")
    reads = me + search
    if profile_owner is None:
        checks += reads
    elif profile_owner == "identity" and profile_session_owner == "local":
        if (
            counts["profile_lookup"]
            or counts["profile_me"] != me
            or counts["profile_search"] != search
        ):
            raise RuntimeError("Direct profile requests did not reach Identity locally")
    elif profile_owner == "profile" and profile_session_owner in ("identity", "session"):
        if counts["profile_me"] or counts["profile_search"] or counts["profile_lookup"] < reads:
            raise RuntimeError("Missing or misrouted Profile lookup")
        if profile_session_owner == "identity" and mode == "go":
            if counts["identity_resolve"] < reads:
                raise RuntimeError("Missing Profile session requests in Identity")
        elif profile_session_owner == "session" and mode != "go":
            raise RuntimeError("Invalid Profile session destination")
        else:
            checks += reads
    else:
        raise RuntimeError("Unknown Profile route")
    checks += successful("denied", "404")
    if mode == "split":
        checks += lists
        if counts["resolve_inbox"] or counts["security_preview"] < lists:
            raise RuntimeError("Split Inbox did not use both Identity requests")
    elif counts["security_preview"] or counts["resolve_inbox"] < lists:
        raise RuntimeError("Missing combined Inbox requests")
    if counts["resolve"] < checks:
        raise RuntimeError("Missing Session requests for authenticated operations")
    if reads and not checks and counts["resolve"]:
        raise RuntimeError("Unexpected remote session requests for direct profile reads")


def check_profile_routing(stack, counts, operations):
    route = stack.profile_metadata
    check_routing(
        stack.session_mode,
        counts,
        operations,
        profile_owner=route.get("profile_owner"),
        profile_session_owner=route.get("profile_session_owner"),
    )


WEB_LIST = 200
IOS_LIST = 202


def _web(index):
    # Direct-message senders are even-numbered. Alternate transports by pair.
    return index % 4 < 2


def _eligible(index):
    # Each pair of Web and iOS senders contains a fresh and an older session.
    return index % 8 < 4


async def activity_fixture(stack, http, headers):
    """Run separately from the historical iOS-only fixture."""
    if not stack.name.startswith("sc-load-") or len(headers) != 300:
        raise RuntimeError("Expected disposable Session fixture")
    db = stack.databases["identity"]
    ids = [UUID(h["X-Session-Id"]) for h in headers]
    if await db.fetchval("SELECT current_setting('simplechat.service', true)") == "identity":
        raise RuntimeError("Fixture inserts must not enqueue security notifications")
    async with db.transaction():
        changed = await db.execute(
            """UPDATE sessions SET client=CASE WHEN id = ANY($1::uuid[]) THEN 'web' ELSE 'ios' END,
                   created_at=now()-interval '10 minutes'
               WHERE id = ANY($2::uuid[])""",
            [sid for i, sid in enumerate(ids) if _web(i)],
            ids,
        )
        if changed != "UPDATE 300":
            raise RuntimeError("Incomplete web session fixture")
        account = await db.fetchval("SELECT account_id FROM sessions WHERE id=$1", ids[WEB_LIST])
        events = await db.fetch(
            """INSERT INTO security_events(account_id,kind,created_at,device_name,count,important)
               SELECT $1,'login',now(),'Load',i,true FROM generate_series(1,3) i
               RETURNING id""",
            account,
        )
    for i, h in enumerate(headers):
        if not _web(i):
            continue
        h.update(
            {
                "X-SimpleChat-Client": "web",
                "Cookie": "__Host-sc-access=" + h.pop("Authorization").removeprefix("Bearer "),
                "Origin": stack.env["SIMPLECHAT_WEB_ORIGIN"],
                "X-CSRF-Protection": "1",
            }
        )
    # Check all-unread, read and partially unread before the matched workload.
    for expected in (3, 0, 2):
        if expected != 3:
            await db.execute(
                """INSERT INTO security_preferences(account_id,last_read_id) VALUES($1,$2)
                   ON CONFLICT (account_id) DO UPDATE SET last_read_id=excluded.last_read_id""",
                account,
                events[2 - expected]["id"],
            )
        result = await http.get("/v1/chats", headers=headers[WEB_LIST])
        system = result.json().get("system") if result.status_code == 200 else None
        if not (
            system
            and system["key"] == "security"
            and system["unread_count"] == expected
            and system["last_event"]["id"] == events[-1]["id"]
        ):
            raise RuntimeError("Incorrect security preview")
    other = await http.get("/v1/chats", headers=headers[IOS_LIST])
    if other.status_code != 200 or other.json().get("system") is not None:
        raise RuntimeError("Security preview not scoped to the current session")
    for h in headers:
        h["X-User-Activity"] = "1"


async def reset_activity(stack, headers):
    # Half of each transport group is eligible for a touch immediately.
    db = stack.databases["identity"]
    ids = [UUID(h["X-Session-Id"]) for h in headers]
    marker = await db.fetchval("SELECT clock_timestamp()")
    await db.execute(
        """UPDATE sessions SET last_user_activity_at =
            $3::timestamptz - CASE WHEN id = ANY($1::uuid[]) THEN interval '90 seconds'
                                   ELSE interval '0 seconds' END
            WHERE id = ANY($2::uuid[])""",
        [sid for i, sid in enumerate(ids) if _eligible(i)],
        ids,
        marker,
    )
    return marker


async def audit_activity(stack, headers, marker, sends, result, errors):
    """Compare distinct modified rows against acknowledged sends and RPC counters."""
    ids = [UUID(h["X-Session-Id"]) for h in headers]
    rows = await stack.databases["identity"].fetch(
        """SELECT id, extract(epoch FROM last_user_activity_at - $1::timestamptz) AS offset_s
           FROM sessions WHERE id=ANY($2::uuid[])""",
        marker,
        ids,
    )
    offsets = {r["id"]: r["offset_s"] for r in rows}
    if offsets.keys() != set(ids):
        raise RuntimeError("Missing synthetic sessions after activity window")
    changed = {i for i, sid in enumerate(ids) if offsets[sid] != (-90 if _eligible(i) else 0)}
    premature = {i for i in changed if offsets[ids[i]] < (0 if _eligible(i) else 60)}
    confirmed = [s.user for s in sends if s.ack]
    eligible = {i for i in confirmed if _eligible(i)}
    updates = result["session_rpc"]["updated"]
    result["sessions_changed"] = len(changed)
    result["activity_audit"] = {
        "web_sends": sum(_web(i) for i in confirmed),
        "ios_sends": sum(not _web(i) for i in confirmed),
        "eligible_senders": len(eligible),
        "changed_eligible_senders": len(eligible & changed),
        "premature_updates": len(premature),
    }
    # Concurrent requests can successfully update a single eligible session
    # more than once. Each changed row still requires a successful UPDATE.
    if updates < len(changed) or (sends and (not eligible or not eligible <= changed)):
        errors["missing_activity_updates"] += 1
    if premature or (updates and not changed):
        errors["unexpected_activity_updates"] += 1


async def check_revocation(stack, http, headers):
    """Run after all windows, with no expiry extension and no production sessions."""
    if not stack.name.startswith("sc-load-") or len(headers) != 300:
        raise RuntimeError("Expected disposable Session fixture")
    db = stack.databases["identity"]
    # These two synthetic users previously got 200 during activity_fixture.
    # Revoke the Web session and expire the iOS access token in one commit.
    async with db.transaction():
        await db.execute(
            "UPDATE sessions SET revoked_at=now() WHERE id=$1",
            UUID(headers[WEB_LIST]["X-Session-Id"]),
        )
        await db.execute(
            "UPDATE sessions SET access_expires_at=now() WHERE id=$1",
            UUID(headers[IOS_LIST]["X-Session-Id"]),
        )
    for i in (WEB_LIST, IOS_LIST):
        response = await http.get("/v1/chats", headers=headers[i])
        if response.status_code != 401 or response.json().get("code") != "invalid_session":
            raise RuntimeError("Inactive fixture session still accepted after commit")
    return {"revoked_web": 401, "expired_ios": 401}
