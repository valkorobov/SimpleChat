"""Exercise an offline upgrade and a logical restore. Only disposable Docker volumes."""

import argparse
import asyncio
import os
import secrets
import socket
import subprocess as sp
import sys
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import asyncpg
from archive import AESGCM, Archive, capture, checkpoint, database_url, require, restore
from cutover import table_fingerprints
from simplechat.bootstrap import databases
from simplechat.bootstrap.databases import TABLES, connect, migrate, tables
from simplechat.media.infrastructure.storage import Storage

ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def temporary_cluster(api=False):
    containers = []

    def start(port, *args):
        container = sp.check_output(
            ["docker", "run", "--rm", "-d", "-p", f"127.0.0.1::{port}", *args],
            text=True,
        ).strip()
        containers.append(container)
        address = sp.check_output(
            ["docker", "port", container, f"{port}/tcp"], text=True
        ).strip()
        require(address.startswith("127.0.0.1:"), "Unexpected published port")
        return container, int(address.split(":")[-1])

    try:
        for service in (*TABLES, "chat_write"):
            os.environ["SIMPLECHAT_" + service.upper() + "_PASSWORD"] = (
                secrets.token_hex(32)
            )
        os.environ["POSTGRES_PASSWORD"] = password = secrets.token_hex(32)
        os.environ["MINIO_ROOT_PASSWORD"] = secret = secrets.token_hex(32)
        pg, port = start(
            5432,
            "--tmpfs",
            "/var/lib/postgresql",
            "-e",
            "POSTGRES_USER=simplechat",
            "-e",
            "POSTGRES_PASSWORD",
            "postgres:18-alpine",
        )
        s3, objects = start(
            9000,
            # Use the same filesystem semantics as Compose. MinIO's direct I/O
            # can reject tmpfs. Docker removes this anonymous volume with --rm.
            "--volume",
            "/data",
            "-e",
            "MINIO_ROOT_USER=drill",
            "-e",
            "MINIO_ROOT_PASSWORD",
            "simplechat-minio",
            "server",
            "/data",
        )
        endpoint = f"http://127.0.0.1:{objects}"
        os.environ.update(
            SIMPLECHAT_DATABASE_URL=f"postgresql+asyncpg://simplechat:{password}@127.0.0.1:{port}/simplechat",
            SIMPLECHAT_PG_CONTAINER=pg,
            SIMPLECHAT_S3_ENDPOINT=endpoint,
            SIMPLECHAT_S3_PUBLIC_ENDPOINT=endpoint,
            SIMPLECHAT_S3_ACCESS_KEY="drill",
            SIMPLECHAT_S3_SECRET_KEY=secret,
            SIMPLECHAT_S3_BUCKET="simplechat-drill",
        )
        for _ in range(60):
            if (
                sp.call(
                    [
                        "docker",
                        "exec",
                        pg,
                        "pg_isready",
                        "-U",
                        "simplechat",
                        "-h",
                        "127.0.0.1",
                    ],
                    stdout=sp.DEVNULL,
                )
                == 0
                and sp.call(
                    [
                        "docker",
                        "exec",
                        s3,
                        "wget",
                        "--spider",
                        "-q",
                        "http://127.0.0.1:9000/minio/health/ready",
                    ]
                )
                == 0
            ):
                break
            time.sleep(1)
        else:
            raise TimeoutError("Temporary services not ready")
        if api:
            _, redis_port = start(6379, "redis:8.8.6-alpine")
            _, scan_port = start(
                3310,
                "clamav/clamav:stable-debian13-slim",
            )
            os.environ.update(
                SIMPLECHAT_TEST_DATABASE_URL=f"postgresql+asyncpg://simplechat:{password}@127.0.0.1:{port}/postgres",
                SIMPLECHAT_TEST_REDIS_URL=f"redis://127.0.0.1:{redis_port}/15",
                SIMPLECHAT_TEST_RESTORE="1",
                SIMPLECHAT_CLAMAV_HOST="127.0.0.1",
                SIMPLECHAT_CLAMAV_PORT=str(scan_port),
            )
            wait_ready(redis_port, b"PING\r\n", b"+PONG")
            wait_ready(scan_port, b"zPING\0", b"PONG")
        yield port
    finally:
        if containers:
            sp.run(["docker", "stop", *containers], check=True, stdout=sp.DEVNULL)


def wait_ready(port: int, ping: bytes, pong: bytes) -> None:
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
                sock.sendall(ping)
                if sock.recv(32).startswith(pong):
                    return
        except OSError:
            pass
        time.sleep(2)
    raise TimeoutError(f"Temporary service on port {port} did not respond")


async def expect_failure(coroutine, reason: str) -> None:
    try:
        await coroutine
    except ValueError as exc:
        require(reason in str(exc), f"Unexpected error: {exc}")
    else:
        raise RuntimeError(f"Missing guard: {reason}")


async def verify_role(owner: str, port: int, *, login_name: str | None = None):
    login_name = login_name or owner
    reader = login_name == "chat_read"
    writer = login_name == "chat_write"
    session = login_name == "session"

    async def login(db):
        return await asyncpg.connect(
            user="sc_" + login_name,
            password=os.environ[f"SIMPLECHAT_{login_name.upper()}_PASSWORD"],
            host="127.0.0.1",
            port=port,
            database=db,
        )

    db = await login(owner + "_db")
    try:
        require(
            await db.fetchval("SELECT current_setting('simplechat.service')")
            == ("chat-read" if reader else owner),
            "Invalid role binding",
        )
        readable = [] if session else tables(owner)
        if reader:
            readable = databases.CHAT_READ_TABLES
        if writer:
            readable = databases.CHAT_WRITE_TABLES
        for table in readable:
            await db.fetchval("SELECT 1 FROM " + table + " LIMIT 1")
        for other in ["simplechat", *(s + "_db" for s in TABLES if s != owner)]:
            try:
                wrong = await login(other)
            except asyncpg.InsufficientPrivilegeError:
                continue
            await wrong.close()
            raise RuntimeError(f"{login_name} incorrectly connected to {other}")
        if session:
            require(
                await db.fetchval(databases.SESSION_GRANTS.read_text()),
                "Unexpected Session privileges",
            )
            await db.execute("SELECT id,access_hash FROM sessions LIMIT 0")
            await db.execute("UPDATE sessions SET ip=NULL,region=NULL WHERE false")
            for statement in (
                "SELECT * FROM sessions LIMIT 0",
                "SELECT * FROM refresh_tokens LIMIT 0",
                "SELECT * FROM accounts LIMIT 0",
                "SELECT * FROM security_events LIMIT 0",
                "UPDATE sessions SET revoked_at=now() WHERE false",
                "DELETE FROM sessions WHERE false",
                "CREATE TEMP TABLE extra(id int)",
            ):
                try:
                    await db.execute(statement)
                except asyncpg.InsufficientPrivilegeError:
                    continue
                raise RuntimeError(f"Unexpected Session permission: {statement}")
        elif reader:
            require(
                await db.fetchval("SHOW transaction_read_only") == "on",
                "Chat Read does not default to read-only transactions",
            )
            # SQL permissions must stand on their own if the session opts out.
            await db.execute("SET default_transaction_read_only TO off")
            for statement in (
                "INSERT INTO chats SELECT * FROM chats WHERE false",
                "UPDATE messages SET text=text WHERE false",
                "DELETE FROM chat_events WHERE false",
                "SELECT 1 FROM memberships LIMIT 1 FOR UPDATE",
                "CREATE TEMP TABLE extra(id int)",
                "SELECT * FROM simplechat_schema LIMIT 1",
                "SELECT * FROM group_invites LIMIT 1",
                "SELECT * FROM membership_history LIMIT 1",
                "SELECT * FROM service_outbox LIMIT 1",
                "SELECT * FROM service_inbox LIMIT 1",
            ):
                try:
                    await db.execute(statement)
                except asyncpg.InsufficientPrivilegeError:
                    continue
                raise RuntimeError(f"Unexpected Chat Read permission: {statement}")
        elif writer:
            sql = ROOT / "backend/chat-write-go/internal/server/grants.sql"
            require(await db.fetchval(sql.read_text()), "Unexpected Chat Write grants")
            for statement in (
                "UPDATE memberships SET role='admin' WHERE false",
                "UPDATE chats SET title='test' WHERE false",
                "DELETE FROM messages WHERE false",
                "SELECT * FROM service_outbox LIMIT 1",
                "DELETE FROM service_outbox WHERE false",
                "SELECT * FROM service_inbox LIMIT 1",
                (
                    "INSERT INTO service_outbox(owner,topic,key,kind,payload) VALUES "
                    "('sc_chat_write','chat.events.v1',gen_random_uuid(),'chat.changed','{}')"
                ),
                (
                    "INSERT INTO service_outbox(topic,key,kind,payload) VALUES "
                    "('chat.events.v1',gen_random_uuid(),'push.message','{}')"
                ),
                "CREATE TEMP TABLE extra(id int)",
            ):
                try:
                    await db.execute(statement)
                except asyncpg.InsufficientPrivilegeError:
                    continue
                raise RuntimeError(f"Unexpected Chat Write permission: {statement}")
        elif owner == "chat":
            require(
                await db.fetchval("SELECT count(*) FROM service_outbox") == 1,
                "Missing pending event",
            )
            require(
                await db.fetchval("SELECT count(*) FROM service_inbox") == 1,
                "Missing deduplication marker",
            )
            try:
                await db.execute(
                    "INSERT INTO service_inbox(consumer,event_id,owner) VALUES ('media',gen_random_uuid(),'sc_media')"
                )
            except asyncpg.InsufficientPrivilegeError:
                pass
            else:
                raise RuntimeError("Cross-owner inbox write")
    finally:
        await db.close()


async def verify_chat_outbox():
    """Run real triggers as the writer and verify the existing publisher sees all rows."""
    async with connect("chat_db") as db:
        await db.execute("""
            BEGIN;
            INSERT INTO chats(id,kind,created_at) VALUES ('00000000-0000-0000-0000-000000000001','group',now());
            INSERT INTO memberships(id,account_id,chat_id)
                VALUES(gen_random_uuid(),gen_random_uuid(),'00000000-0000-0000-0000-000000000001');
            SET LOCAL ROLE sc_chat_write;
            SET LOCAL simplechat.service='chat';
            SET LOCAL simplechat.traceparent='writer-test';
            SELECT 1 FROM chats WHERE id='00000000-0000-0000-0000-000000000001' FOR UPDATE;
            INSERT INTO messages(id,chat_id,sender_id,client_message_id,submission_digest,
                                 kind,text,created_seq,updated_seq,content_version,created_at)
                VALUES(gen_random_uuid(),'00000000-0000-0000-0000-000000000001',gen_random_uuid(),
                       gen_random_uuid(),sha256('message'::bytea),'text','test',1,1,1,now());
            INSERT INTO service_outbox(topic,key,kind,payload)
                VALUES('chat.events.v1',gen_random_uuid(),'chat.changed','{}');
            INSERT INTO media_assets(id,upload_id,owner_id,name,kind,size,mime,status,created_at,
                                     available_at,content_size,has_preview,input_removed,removed,copy_from)
                VALUES(gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),'test','file',4,'text/plain',
                       'pending',now(),now(),4,false,false,false,gen_random_uuid());
            UPDATE media_assets SET status='processing' WHERE name='test' AND copy_from IS NOT NULL;
            SET LOCAL ROLE sc_chat;
        """)
        kinds = await db.fetch(
            "SELECT kind FROM service_outbox WHERE traceparent='writer-test' ORDER BY kind"
        )
        require(
            [row[0] for row in kinds] == ["chat.changed", "media.copy", "push.message"],
            "Wrong publisher or missing Chat Write trigger",
        )
        await db.execute("ROLLBACK")


async def run(port: int, root: Path, load: bool):
    async with connect() as db:
        if load:
            sys.path.insert(0, str(ROOT / "ops" / "load"))
            from fixture import seed

            await seed(db, db)
        else:
            await db.execute("""
            INSERT INTO accounts(id,login,created_at) VALUES
                (gen_random_uuid(),'test_login',now()), (gen_random_uuid(),'other_login',now());
            INSERT INTO profiles(account_id,username,display_name) SELECT id,login,login FROM accounts;
            INSERT INTO chat_profiles(account_id,username,display_name,updated_at) SELECT id,login,login,now() FROM accounts;
            """)
        await db.execute("""
        UPDATE accounts SET is_admin=true WHERE id=(SELECT id FROM accounts ORDER BY id LIMIT 1);
        INSERT INTO invites(id,issuer_id,code_hash,max_uses,created_at,expires_at)
        SELECT gen_random_uuid(),id,sha256('legacy'::bytea),1,now(),now()+interval '7 days'
        FROM accounts WHERE is_admin;
        INSERT INTO service_outbox(owner,topic,key,kind,payload) VALUES ('sc_chat','chat.events.v1',gen_random_uuid(),'user.changed','{}');
        INSERT INTO service_inbox(consumer,event_id,owner) VALUES ('chat-media',gen_random_uuid(),'sc_chat');
        """)
        await expect_failure(migrate(), "Existing data")
        await expect_failure(migrate(split=True), "Stop writers")
    # First reproduce an installed five-database stack, including its legacy
    # registry, then upgrade it without repeating the shared-schema transfer.
    initial = root / "initial"
    (initial / "identity").mkdir(parents=True)
    for name in databases.LEGACY_TABLES:
        if name == "chat":
            (initial / name).mkdir()
            for script in (databases.SCHEMAS / name).glob("*.sql"):
                if script.name < "0008":
                    (initial / name / script.name).symlink_to(script.resolve())
            continue
        if name == "notifications":
            (initial / name).mkdir()
        relative = (
            Path(name) / "0001_initial.sql"
            if name in {"identity", "notifications"}
            else Path(name)
        )
        (initial / relative).symlink_to((databases.SCHEMAS / relative).resolve())
    source = Storage.from_env()
    require(source is not None, "Missing object storage")
    source.init()
    archive = Archive(
        root / "backups", root / "ledger", AESGCM(AESGCM.generate_key(bit_length=256))
    )
    url = os.environ["SIMPLECHAT_DATABASE_URL"]
    with (
        patch.object(databases, "TABLES", databases.LEGACY_TABLES),
        patch.object(databases, "SCHEMAS", initial),
    ):
        await migrate(split=True)
    # Read the old schema with today's inventory, as an operator would before rollout.
    old_snapshot = await capture(archive, url, source)
    old_receipt = await checkpoint(archive, url, old_snapshot)
    async with connect() as db:
        original = dict(
            await db.fetch("SELECT service,created_at FROM simplechat_databases")
        )
        require(
            original.keys() == databases.LEGACY_TABLES.keys(),
            "Expected five registered databases",
        )
    # The cold archive uses this same comparison across the new default column.
    fingerprint = databases.fingerprint_row_sql("profiles")
    query = f"SELECT {fingerprint}::text FROM profiles t ORDER BY account_id"
    pg = ["docker", "exec", "-i", os.environ["SIMPLECHAT_PG_CONTAINER"]]
    cold_before = table_fingerprints(pg, ["identity"], split=True)
    async with connect("identity_db") as db:
        before = await db.fetch(query)
        require(
            len(before) == (1000 if load else 2), "Missing profiles before migration"
        )
    # Restore a real pre-registry dump with the old schema before upgrading the
    # live fixture. The new reader must recreate ownership without an edit.
    prefix = "simplechat_restore_" + uuid4().hex[:16]
    async with connect() as admin:
        for owner in TABLES:
            await admin.execute(f"CREATE DATABASE {prefix}_{owner} TEMPLATE template0")
    target = replace(source, bucket="simplechat-restore-" + uuid4().hex)
    await restore(archive, database_url(url, prefix), target, old_snapshot, old_receipt)
    async with connect(prefix + "_identity") as db:
        require(await db.fetch(query) == before, "Restore changed public profiles")
        require(
            await db.fetchval("SELECT count(*) FROM username_claims") == len(before),
            "Missing restored claims",
        )
        await db.execute("SELECT sc_verify_usernames()")
        require(
            await db.fetchval("SELECT revoked_at IS NOT NULL FROM invites"),
            "Legacy code survived a disaster restore",
        )
    await expect_failure(migrate(split=True), "unsplit")
    with patch.dict(os.environ, SIMPLECHAT_CHAT_WRITE_PASSWORD=""):
        await expect_failure(migrate(), "SIMPLECHAT_CHAT_WRITE_PASSWORD")
    await migrate()
    async with connect() as db:
        require(
            await db.fetchval(
                "SELECT to_regrole('sc_chat_read') IS NULL AND to_regrole('sc_session') IS NULL "
                "AND to_regrole('sc_chat_write') IS NOT NULL"
            ),
            "Expected the mandatory Chat Write login and no optional logins",
        )
    os.environ["SIMPLECHAT_CHAT_READ_PASSWORD"] = secrets.token_hex(32)
    os.environ["SIMPLECHAT_CHAT_WRITE_PASSWORD"] = secrets.token_hex(32)
    os.environ["SIMPLECHAT_SESSION_OWNER"] = "session"
    await expect_failure(migrate("identity"), "SIMPLECHAT_SESSION_PASSWORD")
    os.environ["SIMPLECHAT_SESSION_PASSWORD"] = secrets.token_hex(32)
    await migrate()
    async with connect("identity_db") as db:
        await db.execute("GRANT SELECT ON refresh_tokens TO sc_session")
        require(
            not await db.fetchval(databases.SESSION_GRANTS.read_text()),
            "Session unexpectedly allowed to read refresh tokens",
        )
    await databases.retire_session()
    async with connect("identity_db") as db:
        require(
            await db.fetchval(
                "SELECT NOT rolcanlogin AND NOT has_any_column_privilege(oid, 'sessions', "
                "'SELECT,UPDATE') FROM pg_roles WHERE rolname='sc_session'"
            ),
            "Session login or privileges still active",
        )
    os.environ["SIMPLECHAT_SESSION_PASSWORD"] = secrets.token_hex(32)
    await migrate("identity")
    async with connect("chat_db") as db:
        await db.execute("GRANT UPDATE ON messages TO sc_chat_read")
        await db.execute("GRANT SELECT ON service_outbox TO sc_chat_read")
        await db.execute("GRANT INSERT(owner) ON service_outbox TO sc_chat_write")
        writer_check = ROOT / "backend/chat-write-go/internal/server/grants.sql"
        require(
            not await db.fetchval(writer_check.read_text()),
            "Chat Write unexpectedly controls outbox ownership",
        )
        require(
            not await db.fetchval(databases.CHAT_READ_GRANTS_SQL),
            "Unexpected grants passed the startup check",
        )
    await migrate("chat")
    async with connect() as db:
        current = dict(
            await db.fetch("SELECT service,created_at FROM simplechat_databases")
        )
        require(
            current.keys() == TABLES.keys() and original.items() <= current.items(),
            "Upgrade replaced an existing registry entry",
        )
    async with connect("identity_db") as db:
        require(await db.fetch(query) == before, "Upgrade changed public profiles")
        require(
            await db.fetchval("SELECT bool_and(profile_version=1) FROM profiles"),
            "Unexpected initial profile version",
        )
        require(
            table_fingerprints(pg, ["identity"], split=True) == cold_before,
            "Cold upgrade changed Identity data or invalidated a code",
        )
        await db.execute("""
            INSERT INTO invite_grants(account_id,enabled,quota,updated_at)
            SELECT id,true,5,now() FROM accounts WHERE NOT is_admin LIMIT 1;
            INSERT INTO invites(id,issuer_id,code_hash,max_uses,created_at,expires_at,request_id)
            SELECT gen_random_uuid(),account_id,sha256('delegate'::bytea),3,now(),
                   now()+interval '7 days',gen_random_uuid() FROM invite_grants;
        """)
    for owner in TABLES:
        await verify_role(owner, port)
    await verify_role("chat", port, login_name="chat_read")
    await verify_role("chat", port, login_name="chat_write")
    await verify_role("identity", port, login_name="session")
    await verify_chat_outbox()
    print(
        f"Upgrade from five databases, {len(TABLES) * (len(TABLES) + 3)} denied connections, "
        "Chat Read/Write and Session grants, mailboxes and restart verified"
    )

    assets = [uuid4(), uuid4()]
    async with connect("chat_db") as chat:
        require(
            await chat.fetchval("SELECT count(*) FROM messages")
            == (100199 if load else 0),
            "Missing history",
        )
        for asset in assets:
            await chat.execute(
                """
                INSERT INTO media_assets(id,upload_id,owner_id,name,kind,size,mime,status,created_at,available_at,
                                        content_type,content_size,has_preview,input_removed,removed)
                SELECT $1,gen_random_uuid(),account_id,'item','file',4,'text/plain','attached',now(),now(),
                       'text/plain',4,false,true,false FROM chat_profiles LIMIT 1
            """,
                asset,
            )
            source.put(f"objects/{asset}/content", b"data", "text/plain")
    async with connect("profile_db") as db:
        await db.execute("""
            INSERT INTO public_profiles(account_id,username,display_name,profile_version)
            VALUES(gen_random_uuid(),'stale','Stale',1)
        """)
    async with connect("inbox_db") as db:
        await db.execute("""
            INSERT INTO inbox_counts(account_id,chat_id,membership_id,last_event_seq,last_read_seq,unread_count)
            VALUES(gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),2,1,1)
        """)
    sid = await capture(archive, url, source)
    stale = await checkpoint(archive, url, sid)
    async with connect("chat_db") as chat:
        await chat.execute(
            "UPDATE media_assets SET status='expired' WHERE id=$1", assets[1]
        )
    receipt = await checkpoint(archive, url, sid)
    prefix = "simplechat_restore_" + uuid4().hex[:16]
    target = replace(source, bucket="simplechat-restore-" + uuid4().hex)
    async with connect() as admin:
        for owner in TABLES:
            await admin.execute(f"CREATE DATABASE {prefix}_{owner} TEMPLATE template0")
    address = database_url(url, prefix)
    await expect_failure(restore(archive, address, target, sid, stale), "stale")
    report = await restore(archive, address, target, sid, receipt)
    require(
        report["assets"] == 1
        and report["objects"] == 1
        and report["messages"] == (100199 if load else 0),
        "Restore mismatch",
    )
    require(target.size(f"objects/{assets[1]}/content") is None, "Removed asset leaked")
    require(target.get(f"objects/{assets[0]}/content", 4) == b"data", "Object mismatch")
    async with connect(prefix + "_identity") as db:
        require(
            not await db.fetchval("SELECT EXISTS(SELECT FROM sessions)"),
            "Live sessions restored",
        )
        require(
            await db.fetchval("SELECT bool_and(revoked_at IS NOT NULL) FROM invites")
            and await db.fetchval(
                "SELECT count(*) FROM invite_audit WHERE action='revoked' AND actor_id IS NULL "
                "AND details->>'reason'='restore'"
            )
            == 2,
            "Missing system revocations",
        )
    async with connect(prefix + "_chat") as db:
        require(
            await db.fetchval("SELECT count(*) FROM service_inbox") == 1,
            "Missing restored inbox",
        )
    async with connect(prefix + "_inbox") as db:
        require(
            not await db.fetchval("SELECT EXISTS(SELECT FROM inbox_counts)"),
            "Stale inbox",
        )
    for owner, table in (("chat", "chat_profiles"), ("profile", "public_profiles")):
        async with connect(prefix + "_" + owner) as db:
            require(
                await db.fetchval(f"SELECT count(*) FROM {table}") == len(before)
                and not await db.fetchval(
                    f"SELECT EXISTS(SELECT FROM {table} WHERE username='stale' OR profile_version=0)"
                ),
                "Stale profile projection",
            )
    await expect_failure(restore(archive, address, target, sid, receipt), "empty")

    # A newer checkpoint cannot authorize an old grant, even if restore would
    # revoke all corresponding links. Import must roll back in the first owner.
    async with connect("identity_db") as db:
        await db.execute("""
            UPDATE invites SET revoked_at=now() WHERE issuer_id IN (SELECT account_id FROM invite_grants);
            UPDATE invite_grants SET enabled=false,version=version+1,updated_at=now();
        """)
    receipt = await checkpoint(archive, url, sid)
    prefix = "simplechat_restore_" + uuid4().hex[:16]
    async with connect() as admin:
        for owner in TABLES:
            await admin.execute(f"CREATE DATABASE {prefix}_{owner} TEMPLATE template0")
    target = replace(source, bucket="simplechat-restore-" + uuid4().hex)
    await expect_failure(
        restore(archive, database_url(url, prefix), target, sid, receipt),
        "restore rejected for identity",
    )
    async with connect(prefix + "_identity") as db:
        require(
            await db.fetchval("SELECT to_regclass('public.accounts') IS NULL"),
            "Rejected invitation checkpoint leaked a partial restore",
        )
    print(
        "Seven logical dumps, profile rebuild, access ledger, invitation and object revocation, "
        "and empty-target guards verified"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--load", action="store_true", help="Include 100,199 messages")
    parser.add_argument(
        "--api",
        action="store_true",
        help="Verify sign-in and file access after restore",
    )
    args = parser.parse_args()
    os.chdir(ROOT / "backend")
    # Neither the drill nor its API processes should load an operator's credentials.
    for key in list(os.environ):
        if key.startswith(("SIMPLECHAT_", "OTEL_")):
            del os.environ[key]
    with temporary_cluster(args.api) as port, TemporaryDirectory() as root:
        if args.api:
            # The Go integration suite creates and drops chat_db and its service
            # roles. Run it on the fresh cluster before the migration drill.
            sp.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "-s",
                    "tests/integration/test_disaster_recovery.py",
                ],
                check=True,
            )
        sp.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
        asyncio.run(run(port, Path(root), args.load))
