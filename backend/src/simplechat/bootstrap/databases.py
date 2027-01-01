"""One migration history and one database per owner. Only the migration image needs cluster access."""

import argparse
import asyncio
import hashlib
import os
import re
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import asyncpg
from sqlalchemy.engine import make_url

from simplechat.bootstrap.settings import database_url

# Source order is a valid load order for each service's local foreign keys.
LEGACY_TABLES = {
    "identity": (
        "accounts profiles invites invite_redemptions security_preferences security_events "
        "auth_keys auth_challenges sessions refresh_tokens refresh_operations ws_tickets "
        "approval_requests protection_operations recovery_codes recovery_contacts recovery_requests"
    ).split(),
    "chat": (
        "chat_profiles chats direct_chats memberships read_receipts membership_history "
        "user_blocks group_invites media_assets messages message_reactions chat_events chat_event_floors"
    ).split(),
    "media": ["media_jobs"],
    "notifications": ["push_devices", "push_jobs"],
    "realtime": ["account_presence"],
}
TABLES = {
    **LEGACY_TABLES,
    "chat": [*LEGACY_TABLES["chat"], "voice_transcriptions"],
    "identity": [
        *LEGACY_TABLES["identity"],
        "username_claims",
        "username_history",
        "invite_policy",
        "invite_grants",
        "invite_audit",
    ],
    "notifications": [
        *LEGACY_TABLES["notifications"],
        "voip_devices",
        "web_push_state",
        "call_activities",
    ],
    "profile": ["public_profiles"],
    "inbox": ["inbox_counts"],
}
OUTBOX = {"identity", "chat", "media"}
INBOX = {"chat", "media", "notifications", "profile"}
# Additional logins for chat_db, never migration or backup owners.
CHAT_WRITE_TABLES = (
    "chats",
    "direct_chats",
    "memberships",
    "user_blocks",
    "chat_profiles",
    "messages",
    "message_reactions",
    "media_assets",
    "chat_events",
    "chat_event_floors",
)
CHAT_READ_TABLES = (
    "chats",
    "direct_chats",
    "memberships",
    "user_blocks",
    "read_receipts",
    "chat_profiles",
    "messages",
    "message_reactions",
    "media_assets",
    "chat_events",
    "chat_event_floors",
)

# Check effective privileges (including PUBLIC and column grants), both when
# provisioning the login and before serving requests with it.
CHAT_READ_GRANTS_SQL = f"""
    WITH relations AS (
        SELECT oid, relname IN ({", ".join(f"'{table}'" for table in CHAT_READ_TABLES)}) AS allowed
        FROM pg_class WHERE relnamespace='public'::regnamespace
                        AND relkind IN ('r','p','v','m','f')
    )
    SELECT has_schema_privilege('sc_chat_read', 'public', 'USAGE')
       AND NOT has_schema_privilege('sc_chat_read', 'public', 'CREATE')
       AND NOT has_database_privilege('sc_chat_read', current_database(), 'CREATE,TEMP')
       AND (SELECT count(*) FROM relations WHERE allowed) = {len(CHAT_READ_TABLES)}
       AND NOT EXISTS (
           SELECT FROM relations
           WHERE has_table_privilege('sc_chat_read', oid, 'SELECT') != allowed
              OR (NOT allowed AND has_any_column_privilege('sc_chat_read', oid, 'SELECT'))
              OR has_any_column_privilege('sc_chat_read', oid, 'INSERT,UPDATE,REFERENCES')
              OR has_table_privilege('sc_chat_read', oid, 'DELETE,TRUNCATE,TRIGGER,MAINTAIN')
       )
"""
SCHEMAS = Path(__file__).resolve().parents[3] / "migrations/services"
if not SCHEMAS.is_dir():  # Non-editable install in the migration image.
    SCHEMAS = Path("migrations/services")
SESSION_GRANTS = SCHEMAS.parents[1] / "session-go/internal/server/grants.sql"


def tables(name: str, *, legacy: bool = False) -> list[str]:
    return [
        *(LEGACY_TABLES if legacy else TABLES)[name],
        *(["service_outbox"] if name in OUTBOX else []),
        *(["service_inbox"] if name in INBOX else []),
    ]


def fingerprint_row_sql(table: str) -> str:
    """Canonical JSONB for row t when comparing a cold snapshot across a schema upgrade."""
    # Ignore only post-0018 defaults, preserving non-default values and nested JSON.
    additions = {
        "invites": ("request_id",),
        "profiles": ("bio", "username_changed_at"),
        "chats": ("saved_owner_id",),
        "messages": (
            "reply_to_message_id",
            "forward_author",
            "origin_chat",
            "origin_message",
            "origin_title",
        ),
        "media_assets": ("waveform", "forward_key", "forward_digest", "copy_from"),
        "chat_events": ("membership_action", "subject_membership_id"),
        "push_devices": (
            "preview_version",
            "preview_public_key",
            "web_mode",
            "web_key_id",
            "web_message_since",
            "web_membership_since",
            "web_security_since",
            "web_call_since",
        ),
        "push_jobs": ("membership_seq",),
    }
    if table == "chat_profiles":
        return (
            "(CASE WHEN to_jsonb(t)->'profile_version'='0'::jsonb"
            " THEN to_jsonb(t)-'profile_version' ELSE to_jsonb(t) END)"
        )
    if table in additions:
        keys = ", ".join(
            f"CASE WHEN to_jsonb(t)->>'{name}' IS NULL THEN '{name}' END"
            for name in additions[table]
        )
        if table == "profiles":
            keys += ", CASE WHEN to_jsonb(t)->>'profile_version'='1' THEN 'profile_version' END"
        if table == "push_devices":
            keys += ", CASE WHEN to_jsonb(t)->>'channel'='apns' THEN 'channel' END"
        return f"(to_jsonb(t) - array_remove(ARRAY[{keys}], NULL))"
    return "to_jsonb(t)"


def require(condition: object, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


@asynccontextmanager
async def connect(database: str | None = None) -> AsyncIterator[asyncpg.Connection]:
    url = make_url(database_url()).set(drivername="postgresql", database=database)
    conn = await asyncpg.connect(url.render_as_string(hide_password=False))
    try:
        yield conn
    finally:
        await conn.close()


async def _prepare(admin: asyncpg.Connection, name: str, registered: bool, restore: bool) -> None:
    db = name + "_db"
    tag = "SimpleChat/" + name
    row = await admin.fetchrow(
        """
        SELECT shobj_description(oid,'pg_database') AS tag,
               datdba=(SELECT oid FROM pg_roles WHERE rolname=current_user) AS owned
        FROM pg_database WHERE datname=$1
    """,
        db,
    )
    if row:
        require(
            row["owned"] and (row["tag"] == tag or restore), f"Refusing unrecognized database {db}"
        )
    else:
        require(
            not registered and (not restore or name not in LEGACY_TABLES),
            f"Missing database {db}. Restore it before migration",
        )
        await admin.execute(f"CREATE DATABASE {db} TEMPLATE template0")
        await admin.execute(f"COMMENT ON DATABASE {db} IS '{tag}'")
        await admin.execute(f"REVOKE ALL ON DATABASE {db} FROM PUBLIC")


async def _schema(conn: asyncpg.Connection, name: str, existing: bool) -> None:
    initialized = await conn.fetchval("SELECT to_regclass('public.simplechat_schema') IS NOT NULL")
    if not initialized:
        require(not existing, f"Missing migration history for {name}")
        require(
            not await conn.fetchval(
                "SELECT EXISTS(SELECT FROM pg_tables WHERE schemaname='public')"
            ),
            f"Refusing nonempty database for {name}",
        )
        await conn.execute("""
            CREATE TABLE simplechat_schema (
                version text PRIMARY KEY, service text NOT NULL, sha256 text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT clock_timestamp()
            )
        """)
    history = await conn.fetch(
        "SELECT version,service,sha256 FROM simplechat_schema ORDER BY version"
    )
    scripts = sorted((SCHEMAS / name).glob("*.sql"))
    require(scripts and len(history) <= len(scripts), f"Unknown migration history for {name}")
    for index, path in enumerate(scripts):
        require(
            path.name.startswith(f"{index + 1:04d}_"), f"Unexpected migration number {path.name}"
        )
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if index < len(history):
            require(
                tuple(history[index]) == (path.name, name, digest),
                f"Migration changed: {name}/{path.name}",
            )
            continue
        await conn.execute(raw.decode())
        await conn.execute(
            "INSERT INTO simplechat_schema(version,service,sha256) VALUES ($1,$2,$3)",
            path.name,
            name,
            digest,
        )
    found = {
        row[0]
        for row in await conn.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' AND tablename!='simplechat_schema'"
        )
    }
    require(found == set(tables(name)), f"Unexpected tables in {name}_db")


async def _login(conn: asyncpg.Connection, name: str, db: str, role: str, password: str) -> None:
    privileged = await conn.fetchval(
        """
        SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
               OR EXISTS(SELECT FROM pg_auth_members WHERE member=pg_roles.oid)
        FROM pg_roles WHERE rolname=$1
    """,
        role,
    )
    require(not privileged, f"Unexpected privileged login {role}")
    if privileged is None:
        await conn.execute(f"CREATE ROLE {role} LOGIN")
    await conn.execute(f"ALTER ROLE {role} PASSWORD '{password}'")
    await conn.execute(f"ALTER ROLE {role} IN DATABASE {db} SET simplechat.service TO '{name}'")
    await conn.execute(f"REVOKE ALL ON DATABASE {db} FROM PUBLIC")


async def _grant(conn: asyncpg.Connection, name: str) -> None:
    role = f"sc_{name}"
    db = f"{name}_db"
    await _login(conn, name, db, role, os.environ[f"SIMPLECHAT_{name.upper()}_PASSWORD"])
    await conn.execute(f"GRANT CONNECT ON DATABASE {db} TO {role}")
    await conn.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
    await conn.execute(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON {', '.join(TABLES[name])} TO {role}"
    )
    if name in OUTBOX:
        await conn.execute(f"GRANT SELECT, INSERT, DELETE ON service_outbox TO {role}")
    if name in INBOX:
        await conn.execute(f"GRANT SELECT, INSERT ON service_inbox TO {role}")


async def _revoke_session(conn: asyncpg.Connection) -> None:
    await conn.execute("""
        REVOKE ALL ON DATABASE identity_db FROM sc_session;
        REVOKE ALL ON SCHEMA public FROM sc_session;
        REVOKE ALL ON ALL TABLES IN SCHEMA public FROM sc_session;
        REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM sc_session;
    """)


async def _grant_session(conn: asyncpg.Connection, password: str) -> None:
    require(re.fullmatch("[0-9a-f]{64}", password), "Invalid SIMPLECHAT_SESSION_PASSWORD")
    await _login(conn, "identity", "identity_db", "sc_session", password)
    await _revoke_session(conn)
    await conn.execute("""
        ALTER ROLE sc_session LOGIN;
        GRANT CONNECT ON DATABASE identity_db TO sc_session;
        GRANT USAGE ON SCHEMA public TO sc_session;
        GRANT SELECT (id,account_id,client,created_at,last_user_activity_at,generation,
                      access_hash,access_expires_at,revoked_at,restricted_until),
              UPDATE (last_user_activity_at,ip,region) ON sessions TO sc_session;
        GRANT SELECT (id,account_id,kind,created_at,count,important,superseded)
              ON security_events TO sc_session;
        GRANT SELECT (account_id,last_read_id) ON security_preferences TO sc_session;
    """)
    require(await conn.fetchval(SESSION_GRANTS.read_text()), "Unexpected grants for sc_session")


async def retire_session() -> None:
    """Run after switching all clients back to Identity and draining the Go service."""
    async with connect("identity_db") as conn, conn.transaction():
        if not await conn.fetchval("SELECT to_regrole('sc_session') IS NOT NULL"):
            return
        require(
            not await conn.fetchval(
                "SELECT EXISTS(SELECT FROM pg_stat_activity WHERE usename='sc_session')"
            ),
            "Stop Session before retiring its login",
        )
        await conn.execute("ALTER ROLE sc_session NOLOGIN PASSWORD NULL")
        await _revoke_session(conn)


async def _grant_chat_read(conn: asyncpg.Connection, password: str) -> None:
    await _login(conn, "chat-read", "chat_db", "sc_chat_read", password)
    # Reset old grants on upgrades, including tables removed from the allowlist.
    await conn.execute(f"""
        ALTER ROLE sc_chat_read IN DATABASE chat_db SET default_transaction_read_only TO on;
        REVOKE ALL ON DATABASE chat_db FROM sc_chat_read;
        REVOKE ALL ON SCHEMA public FROM sc_chat_read;
        REVOKE ALL ON ALL TABLES IN SCHEMA public FROM sc_chat_read;
        REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM sc_chat_read;
        GRANT CONNECT ON DATABASE chat_db TO sc_chat_read;
        GRANT USAGE ON SCHEMA public TO sc_chat_read;
        GRANT SELECT ON {", ".join(CHAT_READ_TABLES)} TO sc_chat_read;
    """)
    require(await conn.fetchval(CHAT_READ_GRANTS_SQL), "Unexpected grants for sc_chat_read")


async def _grant_chat_write(conn: asyncpg.Connection, password: str) -> None:
    # The marker drives both existing outbox triggers. The distinct login
    # may enqueue changes, but never consume or acknowledge the shared queue.
    await _login(conn, "chat", "chat_db", "sc_chat_write", password)
    await conn.execute(f"""
        REVOKE ALL ON DATABASE chat_db FROM sc_chat_write;
        REVOKE ALL ON SCHEMA public FROM sc_chat_write;
        REVOKE ALL ON ALL TABLES IN SCHEMA public FROM sc_chat_write;
        REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM sc_chat_write;
        GRANT CONNECT ON DATABASE chat_db TO sc_chat_write;
        GRANT USAGE ON SCHEMA public TO sc_chat_write;
        GRANT SELECT ON {", ".join(CHAT_WRITE_TABLES)} TO sc_chat_write;
        GRANT INSERT, UPDATE ON chat_profiles, messages, media_assets TO sc_chat_write;
        GRANT INSERT, DELETE ON message_reactions TO sc_chat_write;
        GRANT INSERT ON chat_events TO sc_chat_write;
        GRANT UPDATE(last_event_seq) ON chats TO sc_chat_write;
        GRANT UPDATE(hidden) ON memberships TO sc_chat_write;
        GRANT INSERT(topic, key, kind, payload) ON service_outbox TO sc_chat_write;
    """)


async def _transfer(
    source: asyncpg.Connection, target: asyncpg.Connection, name: str, table: str, *, resume: bool
) -> None:
    # Both sides are administrative connections. Shared mailboxes are partitioned by role.
    predicate = f" WHERE owner='sc_{name}'" if table.startswith("service_") else ""
    order = await source.fetchval(
        """
        SELECT string_agg(quote_ident(a.attname),',' ORDER BY k.ord)
        FROM pg_index i CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(num,ord)
        JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.num
        WHERE i.indrelid=$1::text::regclass AND i.indisprimary
    """,
        table,
    )
    require(order, f"Missing source primary key for {table}")
    columns = await source.fetchval(
        """
        SELECT string_agg(quote_ident(attname),',' ORDER BY attnum)
        FROM pg_attribute WHERE attrelid=$1::text::regclass AND attnum>0 AND NOT attisdropped
    """,
        table,
    )
    src = f"SELECT {columns} FROM {table}{predicate} ORDER BY {order}"
    dest = f"SELECT {columns} FROM {table} ORDER BY {order}"
    before, after = hashlib.sha256(), hashlib.sha256()
    # Limit memory to a few COPY buffers even for years of history.
    queue: asyncio.Queue[bytes | None] = asyncio.Queue(4)

    async def write(data: bytes) -> None:
        before.update(data)
        if not resume:
            await queue.put(data)

    async def dump() -> None:
        await source.copy_from_query(src, output=write, format="binary")
        if not resume:
            await queue.put(None)

    async def blocks() -> AsyncIterator[bytes]:
        while (part := await queue.get()) is not None:
            yield part

    async def verify(data: bytes) -> None:
        after.update(data)

    async with asyncio.TaskGroup() as group:
        group.create_task(dump())
        if not resume:
            group.create_task(
                target.copy_to_table(
                    table, columns=columns.split(","), source=blocks(), format="binary"
                )
            )
    await target.copy_from_query(dest, output=verify, format="binary")
    require(before.digest() == after.digest(), f"Copy mismatch: {name}/{table}")
    if table in {"security_events", "service_outbox"} and not resume:
        sequence = table + "_id_seq"
        value, called = await source.fetchrow(f"SELECT last_value,is_called FROM {sequence}")
        await target.execute(f"SELECT setval('{sequence}', $1, $2)", value, called)


async def _freeze(source: asyncpg.Connection) -> None:
    require(
        await source.fetchval("SELECT version_num FROM alembic_version") == "0018",
        "Upgrade the source to 0018 before splitting",
    )
    require(
        not await source.fetchval("""
        SELECT EXISTS(SELECT FROM pg_stat_activity WHERE datname=current_database()
        AND backend_type='client backend' AND pid<>pg_backend_pid())
    """),
        "Stop writers and disconnect remaining clients before splitting",
    )
    names = {t for s in LEGACY_TABLES for t in tables(s, legacy=True)}
    await source.execute(f"LOCK TABLE {', '.join(sorted(names))} IN SHARE MODE NOWAIT")
    for table, owners in (("service_inbox", INBOX), ("service_outbox", OUTBOX)):
        require(
            not await source.fetchval(
                f"SELECT EXISTS(SELECT FROM {table} WHERE owner<>ALL($1::text[]))",
                ["sc_" + name for name in owners if name in LEGACY_TABLES],
            ),
            f"Unassigned {table} rows",
        )


async def migrate(
    service: str | None = None, *, split: bool = False, restore: bool = False
) -> None:
    require(service is None or service in TABLES, "Unknown service")
    require(not (split and restore), "Select a single migration mode")
    require(not (service and (split or restore)), "Cutover requires all databases")
    names = [service] if service else list(TABLES)
    writer_password = os.getenv("SIMPLECHAT_CHAT_WRITE_PASSWORD", "")
    if "chat" in names:
        require(
            re.fullmatch("[0-9a-f]{64}", writer_password),
            "Set SIMPLECHAT_CHAT_WRITE_PASSWORD to 32 random bytes encoded as hex",
        )
    async with connect() as admin:
        require(
            await admin.fetchval("SELECT pg_try_advisory_lock(531827906)"),
            "Another migration is running",
        )
        require(
            await admin.fetchval("SELECT current_database()") == "simplechat",
            "Use the Compose maintenance database simplechat",
        )
        legacy = await admin.fetchval("SELECT to_regclass('public.accounts') IS NOT NULL")
        if not legacy:
            require(
                not await admin.fetchval("""
                SELECT EXISTS(SELECT FROM pg_tables WHERE schemaname='public'
                              AND tablename!='simplechat_databases')
            """),
                "Unrecognized maintenance database",
            )
        await admin.execute("""
            CREATE TABLE IF NOT EXISTS simplechat_databases(
                service text PRIMARY KEY, created_at timestamptz NOT NULL DEFAULT clock_timestamp())
        """)
        registered = {r[0] for r in await admin.fetch("SELECT service FROM simplechat_databases")}
        require(registered <= TABLES.keys(), "Unknown registered service")
        require(
            not (legacy and not LEGACY_TABLES.keys() <= registered and not split),
            "Existing data found. Follow the offline --split procedure",
        )
        require(not split or (legacy and not registered), "Expected an unsplit source database")
        require(not restore or (not legacy and not registered), "Restore requires a fresh cluster")
        reader_password = os.getenv("SIMPLECHAT_CHAT_READ_PASSWORD") if "chat" in names else None
        session_owner = os.getenv("SIMPLECHAT_SESSION_OWNER", "identity")
        require(session_owner in {"identity", "session"}, "Invalid SIMPLECHAT_SESSION_OWNER")
        use_session = "identity" in names and session_owner == "session"
        if reader_password:
            require(
                re.fullmatch("[0-9a-f]{64}", reader_password),
                "Invalid login configuration for chat-read",
            )
        for name in names:
            password = os.environ.get(f"SIMPLECHAT_{name.upper()}_PASSWORD", "")
            require(
                re.fullmatch("[0-9a-f]{64}", password), f"Invalid login configuration for {name}"
            )
        for name in names:
            await _prepare(admin, name, name in registered, restore)
        async with admin.transaction():
            if split:
                await _freeze(admin)
            async with AsyncExitStack() as stack:
                for name in names:
                    conn = await stack.enter_async_context(connect(name + "_db"))
                    await stack.enter_async_context(conn.transaction())
                    exists = await conn.fetchval(
                        "SELECT to_regclass('public.simplechat_schema') IS NOT NULL"
                    )
                    # Older archives predate one or both rebuildable projections.
                    await _schema(
                        conn, name, name in registered or (restore and name in LEGACY_TABLES)
                    )
                    if split and name in LEGACY_TABLES:
                        for table in tables(name, legacy=True):
                            await _transfer(admin, conn, name, table, resume=exists)
                    if name == "identity" and "username_claims" in TABLES[name]:
                        await conn.execute("SELECT sc_seed_usernames()")
                    if name == "identity" and split and "invite_grants" in TABLES[name]:
                        await conn.execute("SELECT sc_verify_invites()")
                    if restore and name == "chat":
                        await conn.execute("TRUNCATE voice_transcriptions")
                    if restore:
                        await conn.execute(f"COMMENT ON DATABASE {name}_db IS 'SimpleChat/{name}'")
                    await _grant(conn, name)
                    if name == "identity" and use_session:
                        await _grant_session(conn, os.getenv("SIMPLECHAT_SESSION_PASSWORD", ""))
                    if name == "chat" and reader_password:
                        await _grant_chat_read(conn, reader_password)
                    if name == "chat":
                        await _grant_chat_write(conn, writer_password)
                    await admin.execute(
                        "INSERT INTO simplechat_databases(service) VALUES ($1) ON CONFLICT DO NOTHING",
                        name,
                    )
                    print(f"{name}_db: {len(tables(name))} tables checked", flush=True)
            # Do not publish the cluster marker before every service transaction commits.
            await admin.execute("REVOKE CONNECT ON DATABASE simplechat FROM PUBLIC")
            logins = {f"sc_{name}": name for name in names}
            if use_session:
                logins["sc_session"] = "identity"
            if reader_password:
                logins["sc_chat_read"] = "chat"
            if "chat" in names:
                logins["sc_chat_write"] = "chat"
            for role, name in logins.items():
                await admin.execute(f"REVOKE CONNECT ON DATABASE simplechat FROM {role}")
                require(
                    not await admin.fetchval(
                        """
                    SELECT EXISTS(
                        SELECT FROM pg_database
                        WHERE datname=ANY($1::text[]) AND has_database_privilege($2::name,oid,'CONNECT')
                    )
                """,
                        ["simplechat", *(owner + "_db" for owner in TABLES if owner != name)],
                        role,
                    ),
                    f"Unexpected cross-database grants for {role}",
                )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--split", action="store_true", help="Copy the stopped legacy database once")
    mode.add_argument(
        "--restore", action="store_true", help="Adopt verified databases on a fresh restore cluster"
    )
    mode.add_argument("--service", choices=sorted(TABLES), help="Upgrade only this database")
    mode.add_argument(
        "--retire-session", action="store_true", help="Disable the drained Session login"
    )
    options = parser.parse_args()
    try:
        if options.retire_session:
            asyncio.run(retire_session())
        else:
            asyncio.run(migrate(options.service, split=options.split, restore=options.restore))
    except (asyncpg.PostgresError, ExceptionGroup) as error:
        # Database exceptions can carry real rows, SQL and credentials.
        raise SystemExit(
            f"Migration failed ({type(error).__name__}). No cutover marker committed."
        ) from None


if __name__ == "__main__":
    main()
