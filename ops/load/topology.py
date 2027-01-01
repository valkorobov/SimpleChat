"""Generate the private load-only PostgreSQL overlay and run its migration barrier."""

import asyncio
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

OWNERS = ("identity", "chat", "media", "notifications", "realtime", "profile", "inbox")
# (shared_buffers KiB, wal_buffers KiB, max_connections) per instance.
# The seven application budgets add up to 120 connections including LISTEN.
BUDGETS = {
    "shared": {"db": (131072, 4096, 160)},
    "chat": {"db": (65536, 2048, 120), "db-chat": (65536, 2048, 40)},
    "chat-notifications": {
        "db": (49152, 1536, 96),
        "db-chat": (65536, 2048, 40),
        "db-notifications": (16384, 512, 24),
    },
}


def instances(mode):
    if mode is None:
        return {"db": OWNERS}
    if mode not in BUDGETS:
        raise ValueError("Invalid PostgreSQL load topology")
    return {
        service: tuple(owner for owner in OWNERS if destination(mode, owner) == service)
        for service in BUDGETS[mode]
    }


def destination(mode, owner):
    dedicated = "db-" + owner
    return dedicated if mode and dedicated in BUDGETS[mode] else "db"


def volume(service):
    return "pgdata" + service.removeprefix("db")


def clients(session):
    # Compose service -> (database owner, login suffix)
    result = {("presence" if owner == "realtime" else owner): (owner, owner) for owner in OWNERS}
    result["chat-read"] = ("chat", "chat_read")
    result["chat-write"] = ("chat", "chat_write")
    if session == "go":
        result["session"] = ("identity", "session")
    return result


def client_url(mode, owner, login, password):
    driver = (
        "postgresql"
        if login in ("session", "chat_read", "chat_write", "notifications", "profile")
        else "postgresql+asyncpg"
    )
    return f"{driver}://sc_{login}:{password}@{destination(mode, owner)}/{owner}_db"


def overlay(stack, repeat):
    mode = stack.storage_topology
    services, volumes = {}, {}
    for service, (shared, wal, connections) in BUDGETS[mode].items():
        params = [
            f"shared_buffers={shared}kB",
            f"wal_buffers={wal}kB",
            f"max_connections={connections}",
        ]
        if stack.storage_diagnostics:
            params += [
                "track_io_timing=on",
                "track_wal_io_timing=on",
                "log_checkpoints=on",
            ]
        db = services[service] = {
            "command": ["postgres", *(arg for p in params for arg in ("-c", p))],
            # The image also starts a socket-only server during initdb.
            # The migration barrier must wait for the real TCP listener.
            "healthcheck": {
                "test": [
                    "CMD",
                    "pg_isready",
                    "-h",
                    "127.0.0.1",
                    "-U",
                    "simplechat",
                    "-d",
                    "simplechat",
                ],
                "start_period": "60s",
                "start_interval": "1s",
                "interval": "30s",
                "timeout": "3s",
                "retries": 3,
            },
        }
        if service != "db":
            volumes[volume(service)] = {}
            db.update(
                image="postgres:18-alpine",
                environment={
                    "POSTGRES_USER": "simplechat",
                    "POSTGRES_DB": "simplechat",
                    "POSTGRES_PASSWORD": "${LOAD_DB_PASSWORD:?missing synthetic credentials}",
                },
                volumes=[f"{volume(service)}:/var/lib/postgresql"],
                ports=["127.0.0.1::5432"],
            )
    for role, (owner, login) in clients(stack.session_mode).items():
        if destination(mode, owner) == "db":
            continue
        placeholder = "${SIMPLECHAT_" + login.upper() + "_PASSWORD:?missing synthetic credentials}"
        services[role] = {
            "environment": {"SIMPLECHAT_DATABASE_URL": client_url(mode, owner, login, placeholder)}
        }
    services["migrate"] = {
        "depends_on": {name: {"condition": "service_healthy"} for name in stack.pg_owners},
        "volumes": [f"{Path(__file__).resolve()}:/tmp/load-topology.py:ro"],
        "command": ["python", "/tmp/load-topology.py"],
        "environment": {
            "LOAD_STORAGE_TOPOLOGY": mode,
            "LOAD_REPEAT_MIGRATIONS": "1" if repeat else "0",
        },
    }
    if not stack.storage_diagnostics and getattr(stack, "inbox_impl", "python") == "go":
        services["inbox"] = {"environment": {"SIMPLECHAT_LOAD_LIST_PROBE": "1"}}
    elif not stack.storage_diagnostics:
        services["inbox"] = {
            "command": ["python", "/tmp/list_probe.py"],
            "volumes": ["../ops/load/list_probe.py:/tmp/list_probe.py:ro"],
        }
    if getattr(stack, "profile_owner", None):
        services.setdefault("profile", {}).setdefault("environment", {})[
            "SIMPLECHAT_LOAD_PROFILE_TIMINGS"
        ] = "1"
    return {"services": services, "volumes": volumes}


@contextmanager
def configured(stack, *, repeat):
    # Keep the existing --env-file /dev/null and fixed project directory. Only
    # Compose placeholders, never generated credentials, go into this file.
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json") as config:
        json.dump(overlay(stack, repeat), config)
        config.flush()
        stack.command += ["-f", config.name]
        try:
            yield
        finally:
            del stack.command[-2:]


def verify_routes(stack, services):
    """Reject any unexpected DSN before migration can touch a server."""
    mode = stack.storage_topology
    expected = instances(mode)
    if {s for s in services if s == "db" or s.startswith("db-")} != expected.keys():
        raise RuntimeError("Unexpected topology services")
    migration = services["migrate"]
    admin = stack.env["LOAD_DB_PASSWORD"]
    if (
        migration["environment"]["SIMPLECHAT_DATABASE_URL"]
        != f"postgresql+asyncpg://simplechat:{admin}@db/simplechat"
        or migration["environment"]["LOAD_STORAGE_TOPOLOGY"] != mode
    ):
        raise RuntimeError("Unexpected migration target")
    for service in expected:
        if (
            services[service]["environment"]["POSTGRES_PASSWORD"] != admin
            or migration["depends_on"][service]["condition"] != "service_healthy"
        ):
            raise RuntimeError("Missing PostgreSQL barrier")
    for app, (owner, login) in clients(stack.session_mode).items():
        url = services[app]["environment"]["SIMPLECHAT_DATABASE_URL"]
        password = stack.env["SIMPLECHAT_" + login.upper() + "_PASSWORD"]
        target = client_url(mode, owner, login, password)
        if app == "inbox" and getattr(stack, "inbox_impl", None) == "go":
            target = target.replace("postgresql+asyncpg://", "postgresql://")
        if url != target:
            raise RuntimeError(f"Unexpected database URL for {app}")


# Render only the part after the credentials, never the full DSN.
INSPECT_ROUTES = """{{index .Config.Labels "com.docker.compose.service"}}
{{- range .Config.Env}}
  {{- if eq (index (split . "=") 0) "SIMPLECHAT_DATABASE_URL"}}
    {{- if eq (len (split . "@")) 2}} {{index (split . "@") 1}}{{else}} invalid{{end}}
  {{- end}}
{{- end}}"""


def verify_live_routes(stack, lines):
    observed = {}
    for line in lines.splitlines():
        role, *targets = line.split()
        if targets:
            if role in observed or len(targets) != 1:
                raise RuntimeError("Unexpected database client replica")
            observed[role] = targets[0]
    expected = {
        role: f"{destination(stack.storage_topology, owner)}/{owner}_db"
        for role, (owner, _) in clients(stack.session_mode).items()
    }
    if observed != expected:
        raise RuntimeError("Live database routes differ from requested topology")


async def verify_instance(stack, service, owners):
    import asyncpg

    conn = await asyncpg.connect(
        host="127.0.0.1",
        port=await stack.port(service, 5432),
        user="simplechat",
        password=stack.env["LOAD_DB_PASSWORD"],
        database="simplechat",
        timeout=10,
        command_timeout=10,
    )
    try:
        registered = {r[0] for r in await conn.fetch("SELECT service FROM simplechat_databases")}
        databases = {
            r[0]
            for r in await conn.fetch("""
            SELECT datname FROM pg_database
            WHERE NOT datistemplate AND datname NOT IN ('simplechat','postgres')
        """)
        }
        if registered != set(owners) or databases != {name + "_db" for name in owners}:
            raise RuntimeError(f"Database layout mismatch on {service}")
        logins = await conn.fetch("""
           SELECT rolname,datname,has_database_privilege(r.oid,d.oid,'CONNECT') AS allowed
           FROM pg_roles r CROSS JOIN pg_database d
           WHERE rolname ~ '^sc_' AND rolcanlogin AND NOT datistemplate AND datname <> 'postgres'
        """)
        grants = {
            ("sc_" + login, owner + "_db")
            for owner, login in clients(stack.session_mode).values()
            if owner in owners
        }
        if {(r["rolname"], r["datname"]) for r in logins if r["allowed"]} != grants or {
            r["rolname"] for r in logins
        } != {login for login, _ in grants}:
            raise RuntimeError(f"Unexpected instance grants on {service}")
        info = dict(
            await conn.fetchrow("""
            SELECT pg_size_bytes(current_setting('shared_buffers'))/1024 AS shared_buffers_kib,
                   pg_size_bytes(current_setting('wal_buffers'))/1024 AS wal_buffers_kib,
                   current_setting('max_connections')::int AS max_connections,
                   current_setting('superuser_reserved_connections')::int +
                       current_setting('reserved_connections')::int AS reserved_connections
        """)
        )
        actual = (
            info["shared_buffers_kib"],
            info["wal_buffers_kib"],
            info["max_connections"],
        )
        if actual != BUDGETS[stack.storage_topology][service]:
            raise RuntimeError(f"Unexpected buffer or connection budget on {service}")
        # Account for all per-owner fixture connections and three additional observers.
        info["app_connections"] = sum(30 if name == "chat" else 15 for name in owners)
        if (
            info["max_connections"] - info["reserved_connections"]
            < info["app_connections"] + len(owners) + 3
        ):
            raise RuntimeError(f"Insufficient PostgreSQL connection reserve on {service}")
        return await conn.fetchval("SELECT system_identifier FROM pg_control_system()"), info
    finally:
        await conn.close(timeout=5)


async def verify_instances(stack):
    metadata = {}
    identities = set()
    for service, owners in stack.pg_owners.items():
        identifier, info = await verify_instance(stack, service, owners)
        if identifier in identities:
            raise RuntimeError("Expected distinct PostgreSQL instances")
        identities.add(identifier)
        info["owners"] = list(owners)
        for owner in owners:
            conn = stack.databases[owner]
            row = await conn.fetchrow(
                "SELECT current_database(), system_identifier FROM pg_control_system()"
            )
            if tuple(row) != (owner + "_db", identifier):
                raise RuntimeError(f"Wrong PostgreSQL cluster for {owner}")
            history = await conn.fetch(
                "SELECT version, service, sha256 FROM simplechat_schema ORDER BY version"
            )
            scripts = sorted((stack.backend / "migrations" / "services" / owner).glob("*.sql"))
            if not scripts or [tuple(r) for r in history] != [
                (path.name, owner, hashlib.sha256(path.read_bytes()).hexdigest())
                for path in scripts
            ]:
                raise RuntimeError(f"Unexpected migration history for {owner}")
        metadata[service] = info
    return metadata


async def migrate():
    """Only runs in the load project's migrate container, before any app starts."""
    from simplechat.bootstrap import databases

    mode = os.environ["LOAD_STORAGE_TOPOLOGY"]
    instances(mode)
    url = os.environ["SIMPLECHAT_DATABASE_URL"]
    if not re.fullmatch(r"postgresql\+asyncpg://simplechat:[a-f0-9]{64}@db/simplechat", url):
        raise RuntimeError("Expected disposable maintenance database")
    if set(databases.TABLES) != set(OWNERS):
        raise RuntimeError("Update the load topology for changed database owners")
    for _ in range(2 if os.getenv("LOAD_REPEAT_MIGRATIONS") == "1" else 1):
        for owner in OWNERS:
            host = destination(mode, owner)
            os.environ["SIMPLECHAT_DATABASE_URL"] = url.replace("@db/", f"@{host}/")
            # Same per-owner code as simplechat.bootstrap.databases --service.
            await databases.migrate(owner)


if __name__ == "__main__":
    try:
        asyncio.run(migrate())
    except Exception as error:
        raise SystemExit(f"Load database migration failed ({type(error).__name__})") from None
