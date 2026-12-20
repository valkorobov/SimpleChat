"""Opt-in restore drill. Both database names and both S3 buckets are disposable."""

import os
from dataclasses import replace
from pathlib import Path
from time import monotonic
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import make_url

from simplechat.bootstrap.settings import Settings
from simplechat.main import create_app
from simplechat.media.infrastructure.storage import Storage
from tests.integration import test_api, test_media
from tests.integration.test_api import PASSWORD, Session, auth
from tests.integration.test_groups import account, group, join, membership
from tests.socket_client import web_socket

ARCHIVE_DIR = Path(__file__).resolve().parents[3] / "ops" / "backup"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("SIMPLECHAT_TEST_RESTORE") != "1",
        reason="Isolated PostgreSQL tools and S3 required",
    ),
]
api, users, admin = test_api.api, test_api.users, test_api.admin


@pytest.fixture(autouse=True)  # Configure the source bucket before the API loads Storage.
def stores(monkeypatch: pytest.MonkeyPatch):
    marker = uuid4().hex
    monkeypatch.setenv("SIMPLECHAT_S3_PUBLIC_ENDPOINT", os.environ["SIMPLECHAT_S3_ENDPOINT"])
    monkeypatch.setenv("SIMPLECHAT_S3_BUCKET", "simplechat-source-" + marker)
    source = Storage.from_env()
    assert source
    source.init()
    target = replace(source, bucket="simplechat-restore-" + marker)
    try:
        yield source, target
    finally:
        client = source._objects
        existing = {b["Name"] for b in client.list_buckets()["Buckets"]}
        for store in [source, target]:
            if store.bucket in existing:
                for item in client.list_objects_v2(Bucket=store.bucket).get("Contents", []):
                    store.remove(item["Key"])
                client.delete_bucket(Bucket=store.bucket)


async def test_restore_with_live_revocations(
    stores: tuple[Storage, Storage],
    app: FastAPI,
    api: AsyncClient,
    users: tuple[Session, Session],
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(ARCHIVE_DIR))
    import archive

    alice, bob = users
    source, target = stores
    room = await group(api, alice)
    owner = membership(alice, room)
    member = await join(api, alice, room, bob)
    chat = "chats/" + room["chat_id"]

    async def photo(caption: str):
        upload = await test_media.upload(api, owner, room, test_media.picture())
        body = {
            "kind": "photo",
            "asset_id": upload["asset_id"],
            "caption": caption,
            "client_message_id": str(uuid4()),
        }
        response = (
            (await api.post(chat + "/messages", headers=owner, json=body)).raise_for_status().json()
        )
        return "messages/" + response["message_id"], upload["asset_id"]

    retained, _ = await photo("retained")
    erased, removed_id = await photo("removed after snapshot")
    [retained_message, _] = (await api.get(chat + "/messages", headers=auth(bob))).json()["items"]
    seq = retained_message["created_seq"]
    read = {"membership_id": member["membership_id"], "last_read_seq": seq}
    assert (await api.put(chat + "/read", headers=auth(bob), json=read)).is_success
    image = (
        (await api.get(retained + "/attachment", headers=auth(alice))).raise_for_status().content
    )

    db = await archive.connect(settings.database_url)
    try:
        # A restore purges session-specific work, preserving pending media tasks
        # and a consumer's record of already processed commands.
        await db.execute("""
            INSERT INTO service_outbox(owner, topic, key, kind, payload) VALUES
                ('sc_chat', 'notification.commands.v1', gen_random_uuid(), 'push.message',
                 jsonb_build_object('message_id', gen_random_uuid(), 'membership_id', gen_random_uuid())),
                ('sc_identity', 'identity.events.v1', gen_random_uuid(), 'session.revoked',
                 jsonb_build_object('session_id', gen_random_uuid())),
                ('sc_chat', 'media.commands.v1', gen_random_uuid(), 'media.delete',
                 jsonb_build_object('upload_id', gen_random_uuid(), 'private', true, 'incoming', true));
            INSERT INTO service_inbox(owner, consumer, event_id)
            VALUES ('sc_media', 'media', gen_random_uuid());
            INSERT INTO media_jobs(id, kind, payload, available_at)
            VALUES (gen_random_uuid(), 'media.delete',
                    jsonb_build_object('upload_id', gen_random_uuid(), 'private', true, 'incoming', true),
                    now());
        """)
    finally:
        await db.close()

    vault = archive.Archive(tmp_path / "backups", tmp_path / "ledger", AESGCM(os.urandom(32)))
    start = monotonic()
    ticket = (await api.post("sessions/ws-tickets", headers=auth(alice))).json()["ticket"]
    async with web_socket(app, ticket, presence=True) as events:
        assert '"ready"' in (await events.get())["text"]
        sid = await archive.capture(vault, settings.database_url, source)
    first = await archive.checkpoint(vault, settings.database_url, sid)
    assert (await api.delete(erased, headers=owner)).status_code == 200
    assert (await api.delete(chat + "/members/" + account(bob), headers=owner)).status_code == 204
    receipt = await archive.checkpoint(vault, settings.database_url, sid)
    target_name = "simplechat_restore_" + uuid4().hex
    url = (
        make_url(settings.database_url)
        .set(database=target_name)
        .render_as_string(hide_password=False)
    )
    admin_db = await archive.connect(settings.database_url)
    await admin_db.execute(f'CREATE DATABASE "{target_name}" TEMPLATE template0')
    try:
        with pytest.raises(ValueError, match="stale"):
            await archive.restore(vault, url, target, sid, first)
        started = monotonic()
        result = await archive.restore(vault, url, target, sid, receipt)
        assert result["assets"] == 1 and result["objects"] == 2 and result["messages"] == 1
        assert target.size("objects/" + removed_id + "/content") is None
        assert target.size("objects/" + removed_id + "/preview") is None
        db = await archive.connect(url)
        try:
            for table in [
                "sessions",
                "ws_tickets",
                "refresh_tokens",
                "approval_requests",
                "presence_connections",
                "push_jobs",
                "push_devices",
                "auth_challenges",
                "recovery_requests",
            ]:
                assert await db.fetchval(f"SELECT count(*) FROM {table}") == 0
            assert not await db.fetchval("""
                SELECT EXISTS(SELECT FROM service_outbox
                    WHERE topic='notification.commands.v1' OR kind='session.revoked')
            """)
            assert (
                await db.fetchval("""
                SELECT count(*) FROM service_outbox WHERE owner='sc_chat' AND kind='media.delete'
            """)
                == 1
            )
            assert (
                await db.fetchval("SELECT count(*) FROM service_inbox WHERE owner='sc_media'") == 1
            )
            assert await db.fetchval("SELECT count(*) FROM media_jobs") == 1
            assert (
                await db.fetchval(
                    "SELECT count(*) FROM messages WHERE text='removed after snapshot'"
                )
                == 0
            )
        finally:
            await db.close()
        monkeypatch.setenv("SIMPLECHAT_S3_BUCKET", target.bucket)
        app = create_app(replace(settings, database_url=url))
        async with (
            app.router.lifespan_context(app),
            AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://chat.test/v1/",
                headers={"X-SimpleChat-Client": "ios"},
            ) as restored,
        ):
            assert (await restored.get("me", headers=auth(alice))).status_code == 401

            async def login(name: str):
                r = await restored.post(
                    "sessions", json={"login": "private_" + name, "password": PASSWORD}
                )
                return auth(r.raise_for_status().json())

            owner_auth = await login("alice")
            guest_auth = await login("boris")
            [restored_chat] = (await restored.get("chats", headers=owner_auth)).json()["items"]
            assert restored_chat["read_receipts"] == [{"after_seq": "0", "through_seq": seq}]
            assert (await restored.get("chats", headers=guest_auth)).json()["items"] == []
            assert (
                await restored.get(retained + "/attachment", headers=owner_auth)
            ).content == image
            assert (
                await restored.get(erased + "/attachment", headers=owner_auth)
            ).status_code == 404
            assert (
                await restored.get(retained + "/attachment", headers=guest_auth)
            ).status_code == 404
            assert (await restored.get(chat + "/messages", headers=guest_auth)).status_code == 404
        print(
            f"Snapshot to recovery point {started - start:.2f}s. Isolated restore and API verification {monotonic() - started:.2f}s."
        )
    finally:
        await admin_db.execute(f'DROP DATABASE "{target_name}" WITH (FORCE)')
        await admin_db.close()


async def test_credentials_changed_since_backup_roll_back_import(
    stores: tuple[Storage, Storage],
    api: AsyncClient,
    users: tuple[Session, Session],
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(ARCHIVE_DIR))
    import archive

    from tests.integration.test_factors import change

    source, target = stores
    vault = archive.Archive(tmp_path / "backups", tmp_path / "ledger", AESGCM(os.urandom(32)))
    sid = await archive.capture(vault, settings.database_url, source)
    await archive.checkpoint(vault, settings.database_url, sid)
    (
        await change(api, users[0], "password_change", new_password="a-replacement-test-secret")
    ).raise_for_status()
    receipt = await archive.checkpoint(vault, settings.database_url, sid)
    name = "simplechat_restore_" + uuid4().hex
    target_url = (
        make_url(settings.database_url).set(database=name).render_as_string(hide_password=False)
    )
    admin_db = await archive.connect(settings.database_url)
    await admin_db.execute(f'CREATE DATABASE "{name}" TEMPLATE template0')
    try:
        with pytest.raises(ValueError, match="restore rejected"):
            await archive.restore(vault, target_url, target, sid, receipt)
        db = await archive.connect(target_url)
        try:
            assert not await db.fetchval(
                "SELECT EXISTS(SELECT 1 FROM pg_tables WHERE schemaname='public')"
            )
        finally:
            await db.close()
    finally:
        await admin_db.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
        await admin_db.close()
