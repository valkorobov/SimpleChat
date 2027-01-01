from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import MetaData, inspect, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from simplechat.bootstrap import databases
from simplechat.bootstrap.maintenance import purge_closed_group
from simplechat.bootstrap.settings import Settings
from simplechat.messaging.application.ports.outbound import Submission
from simplechat.messaging.infrastructure.persistence.repository import SqlMessageStore
from simplechat.shared.database import Base

pytestmark = pytest.mark.integration
ARCHIVE_DIR = Path(__file__).resolve().parents[3] / "ops" / "backup"


async def test_offline_upgrade_and_reverse(
    legacy_engine: AsyncEngine, alembic_config: Config
) -> None:
    def round_trip(connection: Connection) -> None:
        alembic_config.attributes["connection"] = connection
        command.downgrade(alembic_config, "base")
        assert set(inspect(connection).get_table_names()) <= {"alembic_version"}
        command.upgrade(alembic_config, "head")

    async with legacy_engine.begin() as connection:
        await connection.run_sync(round_trip)


def _verify_notification_tables(connection: Connection) -> None:
    # Go owns these tables. Only the shared service_inbox has an ORM model.
    columns = {
        "push_devices": (
            "id account_id session_id digest ciphertext registered_at bound_at preview_version "
            "preview_public_key channel web_mode web_key_id web_message_since web_membership_since "
            "web_security_since web_call_since"
        ),
        "push_jobs": (
            "id device_id message_id membership_id event_id created_at available_at lease attempts "
            "failed_at last_error traceparent membership_seq"
        ),
        "voip_devices": (
            "id account_id session_id secret_digest digest ciphertext registered_at last_ring"
        ),
        "web_push_state": "session_id revision",
        "call_activities": (
            "id account_id session_id room_id endpoint_id seat_id version digest ciphertext "
            "approved_version expires_at"
        ),
    }
    unique = {
        "push_devices": {("session_id",), ("digest",)},
        "push_jobs": {
            ("device_id", "message_id"),
            ("device_id", "event_id"),
            ("device_id", "membership_id", "membership_seq"),
        },
        "voip_devices": {("session_id",), ("digest",)},
        "call_activities": {("seat_id",), ("digest",)},
    }
    schema = inspect(connection)
    assert set(columns) == set(databases.TABLES["notifications"])
    for table, names in columns.items():
        assert {c["name"] for c in schema.get_columns(table)} == set(names.split())
        primary_key = "session_id" if table == "web_push_state" else "id"
        assert schema.get_pk_constraint(table)["constrained_columns"] == [primary_key]
        keys = {tuple(key["column_names"]) for key in schema.get_unique_constraints(table)}
        assert keys == unique.get(table, set())

    (device,) = schema.get_foreign_keys("push_jobs")
    assert device["constrained_columns"] == ["device_id"]
    assert device["referred_table"] == "push_devices"
    assert device["referred_columns"] == ["id"]
    assert device["options"]["ondelete"] == "CASCADE"
    assert "ix_push_jobs_ready" in {index["name"] for index in schema.get_indexes("push_jobs")}


def _verify_inbox_tables(connection: Connection) -> None:
    schema = inspect(connection)
    assert databases.TABLES["inbox"] == ["inbox_counts"]
    columns = schema.get_columns("inbox_counts")
    assert {col["name"]: str(col["type"]) for col in columns} == {
        "account_id": "UUID",
        "chat_id": "UUID",
        "membership_id": "UUID",
        "last_event_seq": "BIGINT",
        "last_read_seq": "BIGINT",
        "unread_count": "BIGINT",
        "cached_at": "TIMESTAMP",
    }
    assert all(not col["nullable"] for col in columns)
    cached = next(col for col in columns if col["name"] == "cached_at")
    assert cached["type"].timezone and cached["default"] == "now()"
    assert schema.get_pk_constraint("inbox_counts")["constrained_columns"] == [
        "account_id",
        "chat_id",
        "membership_id",
    ]
    assert {c["name"] for c in schema.get_check_constraints("inbox_counts")} == {
        "ck_inbox_counts_cursors"
    }
    assert any(
        idx["column_names"] == ["cached_at"] and not idx["unique"]
        for idx in schema.get_indexes("inbox_counts")
    )


def _verify_profile_tables(connection: Connection) -> None:
    schema = inspect(connection)
    assert databases.TABLES["profile"] == ["public_profiles"]
    columns = schema.get_columns("public_profiles")
    assert {col["name"]: str(col["type"]) for col in columns} == {
        "account_id": "UUID",
        "username": "VARCHAR(32)",
        "display_name": "VARCHAR(80)",
        "profile_version": "BIGINT",
    }
    assert all(not col["nullable"] for col in columns)
    assert schema.get_pk_constraint("public_profiles")["constrained_columns"] == ["account_id"]
    # Events for the former and current owner of a name can arrive out of order.
    assert not schema.get_unique_constraints("public_profiles")
    assert not any(idx["unique"] for idx in schema.get_indexes("public_profiles"))
    assert {c["name"] for c in schema.get_check_constraints("public_profiles")} == {
        "ck_public_profiles_username_format",
        "ck_public_profiles_name_length",
        "ck_public_profiles_positive_version",
    }


def _verify_presence_tables(connection: Connection) -> None:
    schema = inspect(connection)
    assert databases.TABLES["realtime"] == ["account_presence"]
    columns = {col["name"]: col for col in schema.get_columns("account_presence")}
    assert set(columns) == {"account_id", "last_seen_at"}
    assert all(not col["nullable"] for col in columns.values())
    assert str(columns["account_id"]["type"]) == "UUID"
    visit = columns["last_seen_at"]["type"]
    assert str(visit) == "TIMESTAMP" and visit.timezone
    assert schema.get_pk_constraint("account_presence")["constrained_columns"] == ["account_id"]


@pytest.mark.parametrize("service", databases.TABLES)
async def test_service_schema_matches_contract_and_is_repeatable(
    settings: Settings, service: str
) -> None:
    engine = create_async_engine(settings.database_url)
    metadata = MetaData()
    verify_go = {
        "notifications": _verify_notification_tables,
        "profile": _verify_profile_tables,
        "inbox": _verify_inbox_tables,
        "realtime": _verify_presence_tables,
    }.get(service)
    go_tables = databases.TABLES[service] if verify_go else []
    for table in databases.tables(service):
        if table not in go_tables:
            Base.metadata.tables[table].to_metadata(metadata)

    def verify(connection: Connection) -> None:
        if verify_go:
            verify_go(connection)
        context = MigrationContext.configure(
            connection,
            opts={
                "include_name": lambda name, kind, parents: (
                    kind != "table" or (name != "simplechat_schema" and name not in go_tables)
                )
            },
        )
        assert not compare_metadata(context, metadata)

    try:
        async with engine.begin() as conn:
            raw = (await conn.get_raw_connection()).driver_connection
            await databases._schema(raw, service, False)
            await databases._schema(raw, service, True)
            await conn.run_sync(verify)
            await conn.exec_driver_sql("UPDATE simplechat_schema SET sha256='changed'")
            with pytest.raises(ValueError, match="Migration changed"):
                await databases._schema(raw, service, True)
    finally:
        await engine.dispose()


async def test_split_preserves_legacy_message_fingerprints(
    legacy_engine: AsyncEngine, engine: AsyncEngine
) -> None:
    async with legacy_engine.begin() as old, engine.begin() as new:
        source = (await old.get_raw_connection()).driver_connection
        target = (await new.get_raw_connection()).driver_connection
        await source.execute("""
            INSERT INTO accounts (id, login, created_at) VALUES (gen_random_uuid(), 'alice', now());
            INSERT INTO chats (id, kind, created_at, last_event_seq)
            VALUES (gen_random_uuid(), 'group', now(), 2);
            INSERT INTO messages (id, chat_id, sender_id, client_message_id, submission_digest,
                                  kind, text, created_seq, updated_seq, content_version, created_at)
            SELECT gen_random_uuid(), c.id, a.id, gen_random_uuid(), sha256('legacy'::bytea),
                   'text', 'before split', n, n, 1, now()
            FROM chats c CROSS JOIN accounts a CROSS JOIN generate_series(1, 2) n;
        """)
        for table in ("chats", "messages"):
            await databases._transfer(source, target, "chat", table, resume=False)
            await databases._transfer(source, target, "chat", table, resume=True)

        before = await source.fetch("SELECT to_jsonb(t)::text FROM messages t ORDER BY created_seq")
        row = databases.fingerprint_row_sql("messages")
        query = f"SELECT {row}::text FROM messages t ORDER BY created_seq"
        assert len(before) == 2
        assert await source.fetch(query) == before
        assert await target.fetch(query) == before
        assert await target.fetchval("SELECT count(reply_to_message_id) FROM messages") == 0
        await target.execute("""
            UPDATE messages SET reply_to_message_id = (SELECT id FROM messages WHERE created_seq=1)
            WHERE created_seq=2
        """)
        assert await target.fetch(query) != before


async def test_chat_upgrade_keeps_old_messages_and_allows_purging_reply_chains(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initial = databases.SCHEMAS / "chat" / "0001_initial.sql"
    (tmp_path / "chat").mkdir()
    (tmp_path / "chat" / initial.name).symlink_to(initial.resolve())
    engine = create_async_engine(settings.database_url)
    chat_id = uuid4()
    try:
        async with engine.begin() as conn:
            raw = (await conn.get_raw_connection()).driver_connection
            with monkeypatch.context() as patch:
                patch.setattr(databases, "SCHEMAS", tmp_path)
                patch.setitem(databases.TABLES, "chat", databases.LEGACY_TABLES["chat"])
                await databases._schema(raw, "chat", False)
            await raw.execute(
                "INSERT INTO chats (id, kind, created_at) VALUES ($1, 'group', now())", chat_id
            )
            await raw.execute(
                """
                INSERT INTO messages (id, chat_id, sender_id, client_message_id, submission_digest,
                                      kind, text, created_seq, updated_seq, content_version, created_at)
                VALUES (gen_random_uuid(), $1, gen_random_uuid(), gen_random_uuid(), $2,
                        'text', 'original', 1, 1, 1, now())
                """,
                chat_id,
                bytes(32),
            )
            await databases._schema(raw, "chat", True)

        async with AsyncSession(engine) as session, session.begin():
            store = SqlMessageStore(session)
            [original] = await store.latest(chat_id, None, 1)
            assert original.text == "original" and original.reply_to_message_id is None
            parent = original
            for seq in (3, 5):
                reply = replace(
                    original,
                    message_id=uuid4(),
                    client_message_id=uuid4(),
                    reply_to_message_id=parent.message_id,
                    text="reply",
                    created_seq=seq,
                    updated_seq=seq,
                )
                await store.add(Submission(reply, bytes(32)))
                parent = reply
            first, second = await store.following(chat_id, 1, 2)
            assert first.reply_to_message_id == original.message_id
            assert second.reply_to_message_id == first.message_id
            assert await store.following(chat_id, 1, 1) == [first]
            assert await store.following(chat_id, 5, 1) == []

            await session.execute(
                text("UPDATE chats SET closed_at = now() WHERE id=:id"), {"id": chat_id}
            )
            assert await purge_closed_group(session)
            assert await store.latest(chat_id, None, 1) == []
    finally:
        await engine.dispose()


@pytest.mark.parametrize("version", [1, 3])
async def test_notification_upgrade_preserves_bound_device_and_queued_alerts(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    (tmp_path / "notifications").mkdir()
    for path in sorted((databases.SCHEMAS / "notifications").glob("*.sql"))[:version]:
        (tmp_path / "notifications" / path.name).symlink_to(path.resolve())
    tables = [*databases.LEGACY_TABLES["notifications"]]
    if version == 3:
        tables.append("voip_devices")
    engine = create_async_engine(settings.database_url)
    try:
        async with engine.begin() as conn:
            raw = (await conn.get_raw_connection()).driver_connection
            with monkeypatch.context() as patch:
                patch.setattr(databases, "SCHEMAS", tmp_path)
                patch.setitem(databases.TABLES, "notifications", tables)
                await databases._schema(raw, "notifications", False)
            await raw.execute("""
                INSERT INTO push_devices (id, account_id, session_id, digest, ciphertext)
                VALUES (gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 'digest', 'token');
                INSERT INTO push_jobs (device_id, event_id) SELECT id, 42 FROM push_devices;
                INSERT INTO push_jobs (device_id, membership_id, message_id)
                SELECT id, gen_random_uuid(), gen_random_uuid() FROM push_devices;
            """)
            if version == 3:
                await raw.execute("""
                    UPDATE push_devices SET preview_version=1;
                    INSERT INTO voip_devices (id, account_id, session_id, secret_digest)
                    SELECT gen_random_uuid(), account_id, session_id, 'secret' FROM push_devices;
                    INSERT INTO push_jobs (device_id, membership_id, membership_seq)
                    SELECT id, gen_random_uuid(), 1 FROM push_devices;
                """)
            queries = [
                f"SELECT {databases.fingerprint_row_sql(table)}::text FROM {table} t ORDER BY t.id"
                for table in tables
            ]
            before = [await raw.fetch(query) for query in queries]
            await databases._schema(raw, "notifications", True)
            assert await raw.fetchval("SELECT count(*) FROM web_push_state") == 0
            assert await raw.fetchval("SELECT channel FROM push_devices") == "apns"
            assert [await raw.fetch(query) for query in queries] == before
            if version == 1:
                assert await raw.fetchval("SELECT count(*) FROM voip_devices") == 0
                assert await raw.fetchval("SELECT count(preview_version) FROM push_devices") == 0
                assert await raw.fetchval("SELECT count(membership_seq) FROM push_jobs") == 0
                await raw.execute("UPDATE push_devices SET preview_version=1")
            else:
                await raw.execute("""
                    UPDATE push_devices SET channel='web', preview_version=NULL,
                        web_mode='hidden', web_key_id='current'
                """)
            assert await raw.fetch(queries[0]) != before[0]
    finally:
        await engine.dispose()


async def test_web_push_upgrade_preserves_legacy_fingerprint_without_call_consent(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "notifications").mkdir()
    for path in sorted((databases.SCHEMAS / "notifications").glob("*.sql"))[:4]:
        (tmp_path / "notifications" / path.name).symlink_to(path.resolve())
    engine = create_async_engine(settings.database_url)
    try:
        async with engine.begin() as conn:
            raw = (await conn.get_raw_connection()).driver_connection
            with monkeypatch.context() as patch:
                patch.setattr(databases, "SCHEMAS", tmp_path)
                patch.setitem(
                    databases.TABLES,
                    "notifications",
                    [
                        *databases.LEGACY_TABLES["notifications"],
                        "voip_devices",
                        "web_push_state",
                    ],
                )
                await databases._schema(raw, "notifications", False)
            await raw.execute("""
                INSERT INTO push_devices
                    (id,account_id,session_id,digest,ciphertext,channel,web_mode,web_key_id)
                VALUES (gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),
                        'digest','token','web','full','current');
                INSERT INTO web_push_state SELECT session_id,gen_random_uuid()::text FROM push_devices;
                INSERT INTO push_jobs(device_id,event_id) SELECT id,42 FROM push_devices;
            """)
            queries = [
                f"SELECT {databases.fingerprint_row_sql(table)}::text FROM {table} t"
                for table in ("push_devices", "push_jobs", "web_push_state")
            ]
            before = [await raw.fetch(query) for query in queries]
            await databases._schema(raw, "notifications", True)
            assert [await raw.fetch(query) for query in queries] == before
            assert await raw.fetchval("SELECT web_call_since FROM push_devices") is None
            assert await raw.fetchval("SELECT count(*) FROM call_activities") == 0
            await raw.execute("UPDATE push_devices SET web_call_since=clock_timestamp()")
            assert await raw.fetch(queries[0]) != before[0]
    finally:
        await engine.dispose()


async def test_notification_reconciliation_before_and_after_web_push(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(ARCHIVE_DIR))
    import archive

    cleanup = archive.reconciliation("notifications").decode()
    engine = create_async_engine(settings.database_url)
    try:
        async with engine.begin() as conn:
            raw = (await conn.get_raw_connection()).driver_connection
            for path in sorted((databases.SCHEMAS / "notifications").glob("*.sql")):
                await raw.execute(path.read_text())
                await raw.execute("""
                    INSERT INTO push_devices(id, account_id, session_id, digest, ciphertext)
                    VALUES (gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 'digest', 'token');
                    INSERT INTO push_jobs(device_id, event_id) SELECT id, 42 FROM push_devices;
                """)
                has_web = await raw.fetchval(
                    "SELECT to_regclass('public.web_push_state') IS NOT NULL"
                )
                if has_web:
                    await raw.execute("""
                        UPDATE push_devices SET channel='web', web_mode='hidden', web_key_id='active';
                        INSERT INTO web_push_state SELECT session_id, gen_random_uuid()::text
                        FROM push_devices;
                    """)
                if path.name.startswith("0005_"):
                    await raw.execute("UPDATE push_devices SET web_call_since=clock_timestamp()")
                if path.name.startswith("0006_"):
                    await raw.execute("""
                        INSERT INTO call_activities
                        SELECT gen_random_uuid(),account_id,session_id,gen_random_uuid(),
                               gen_random_uuid(),gen_random_uuid(),1,digest,ciphertext,NULL,now()
                        FROM push_devices;
                    """)
                await raw.execute(cleanup)
                assert await raw.fetchval("SELECT count(*) FROM push_devices") == 0
                assert await raw.fetchval("SELECT count(*) FROM push_jobs") == 0
                if has_web:
                    assert await raw.fetchval("SELECT count(*) FROM web_push_state") == 0
                if path.name.startswith("0006_"):
                    assert await raw.fetchval("SELECT count(*) FROM call_activities") == 0
    finally:
        await engine.dispose()


async def test_identity_upgrade_preserves_versions_and_covers_legacy_inserts(settings: Settings):
    db = await asyncpg.connect(
        make_url(settings.database_url)
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )
    try:
        scripts = databases.SCHEMAS / "identity"
        for script in ("0001_initial.sql", "0002_profile_version.sql"):
            await db.execute((scripts / script).read_text())
        await db.execute("SET simplechat.service='identity'")
        start = datetime.now(UTC) - timedelta(days=10)

        async def original_registration(name):
            uid = uuid4()
            await db.execute(
                "INSERT INTO accounts(id,login,created_at) VALUES ($1,$2,$3)", uid, name, start
            )
            await db.execute(
                "INSERT INTO profiles(account_id,username,display_name) VALUES ($1,$2,$2)",
                uid,
                name,
            )
            return uid

        alice = await original_registration("alice")
        await db.execute("UPDATE profiles SET display_name='Alice'")
        query = f"SELECT {databases.fingerprint_row_sql('profiles')}::text FROM profiles t"
        before = await db.fetchval(query)
        await db.execute((scripts / "0003_profile_edit.sql").read_text())
        assert await db.fetchval(query) == before
        assert await db.fetchval("SELECT count(*) FROM service_outbox") == 2
        assert await db.fetchval("SELECT profile_version FROM profiles") == 2
        assert await db.fetchval("SELECT username_changed_at FROM profiles") is None
        assert await db.fetchval("SELECT started_at FROM username_history") == start
        assert await db.fetchval("SELECT account_id FROM username_claims") == alice
        await original_registration("boris")
        await db.execute("SELECT sc_verify_usernames()")
        # Also cover a legacy COPY performed with user triggers disabled.
        await db.execute("DELETE FROM username_claims WHERE username='boris'")
        await db.execute("DELETE FROM username_history WHERE username='boris'")
        with pytest.raises(asyncpg.RaiseError):
            await db.execute("SELECT sc_verify_usernames()")
        await db.execute("SELECT sc_seed_usernames()")
        await db.execute("SELECT sc_seed_usernames()")
        assert await db.fetchval("SELECT count(*) FROM username_history") == 2
        assert await db.fetchval("SELECT count(*) FROM service_outbox") == 3
        await db.execute("UPDATE profiles SET bio='Hello' WHERE username='alice'")
        assert await db.fetchval(query + " WHERE username='alice'") != before
    finally:
        await db.close()


async def test_identity_split_populates_claims_and_preserves_legacy_fingerprint(
    legacy_engine: AsyncEngine, identity_engine: AsyncEngine
) -> None:
    async with legacy_engine.begin() as old, identity_engine.begin() as new:
        source = (await old.get_raw_connection()).driver_connection
        target = (await new.get_raw_connection()).driver_connection
        await source.execute("""
            INSERT INTO accounts(id,login,created_at)
                VALUES(gen_random_uuid(),'origin',now() - interval '100 days');
            INSERT INTO profiles(account_id,username,display_name) SELECT id,'other','Alice' FROM accounts;
        """)
        for table in ("accounts", "profiles"):
            await databases._transfer(source, target, "identity", table, resume=False)
            await databases._transfer(source, target, "identity", table, resume=True)
        query = f"SELECT {databases.fingerprint_row_sql('profiles')}::text FROM profiles t"
        assert await source.fetchval(query) == await target.fetchval(query)
        await target.execute("SELECT sc_seed_usernames()")
        assert await target.fetchval("SELECT username FROM username_claims") == "other"
        assert await target.fetchval(
            "SELECT started_at FROM username_history"
        ) == await source.fetchval("SELECT created_at FROM accounts")


async def test_invite_upgrade_preserves_codes_and_rejects_bad_counters(settings: Settings):
    db = await asyncpg.connect(
        make_url(settings.database_url)
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )
    try:
        scripts = databases.SCHEMAS / "identity"
        for script in ("0001_initial.sql", "0002_profile_version.sql", "0003_profile_edit.sql"):
            await db.execute((scripts / script).read_text())
        issuer, member, iid = uuid4(), uuid4(), uuid4()
        await db.execute(
            """
            INSERT INTO accounts (id,login,created_at,is_admin)
            VALUES ($1,'admin',now(),true), ($2,'guest',now(),false)
        """,
            issuer,
            member,
        )
        await db.execute(
            """
            INSERT INTO invites (id,issuer_id,code_hash,max_uses,uses,created_at,expires_at)
            VALUES ($1,$2,sha256('old'::bytea),4,1,now(),now()+interval '2 days')
        """,
            iid,
            issuer,
        )
        upgrade = (scripts / "0004_service_invites.sql").read_text()
        with pytest.raises(asyncpg.RaiseError, match=str(iid)):
            await db.execute(upgrade)
        await db.execute(
            """
            INSERT INTO invite_redemptions (invite_id,account_id,redeemed_at)
            VALUES ($1,$2,now())
        """,
            iid,
            member,
        )
        query = f"SELECT {databases.fingerprint_row_sql('invites')}::text FROM invites t"
        before = await db.fetchval(query)
        await db.execute(upgrade)
        assert before == await db.fetchval(query)
        assert await db.fetchval("SELECT issuance_enabled FROM invite_policy") is True
        assert await db.fetchval("SELECT count(*) FROM invite_grants") == 0
        await db.execute("UPDATE invites SET request_id=gen_random_uuid()")
        assert before != await db.fetchval(query)
        await db.execute("UPDATE invites SET issuer_id=$1", member)
        with pytest.raises(asyncpg.RaiseError, match=str(member)):
            await db.execute("SELECT sc_verify_invites()")
    finally:
        await db.close()
