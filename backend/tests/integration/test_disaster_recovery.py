"""Opt-in restore drill. All service databases and both S3 buckets are disposable."""

import json
import os
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from pathlib import Path
from time import monotonic
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from simplechat.bootstrap.settings import Settings
from simplechat.media.infrastructure.storage import Storage
from tests.integration import test_api, test_media
from tests.integration.stack import Cluster, gateway
from tests.integration.test_api import PASSWORD, Session, auth
from tests.integration.test_groups import account, group, join, membership
from tests.integration.test_message_actions import command, send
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


@pytest.fixture
async def registry(cluster, monkeypatch):
    monkeypatch.syspath_prepend(str(ARCHIVE_DIR))
    import archive

    # pg_dump needs the fixture administrator, including for the Chat tables
    # that the restricted publisher may not read.
    addresses = {
        owner + "_db": make_url(cluster.settings.database_url)
        .set(database=engine.url.database)
        .render_as_string(hide_password=False)
        for owner, engine in cluster.engines.items()
    }
    original = archive.database_url

    def resolve(url, name):
        if url == cluster.settings.database_url:
            assert name in addresses
            return addresses[name]
        return original(url, name)

    monkeypatch.setattr(archive, "database_url", resolve)
    control = await archive.connect(cluster.settings.database_url)
    try:
        await control.execute(
            "CREATE TABLE simplechat_databases(service text PRIMARY KEY, created_at timestamptz DEFAULT now())"
        )
        await control.executemany(
            "INSERT INTO simplechat_databases(service) VALUES ($1)",
            [(owner,) for owner in cluster.engines],
        )
        yield control
    finally:
        await control.close()


@asynccontextmanager
async def targets(registry, settings):
    import archive

    prefix = "simplechat_restore_" + uuid4().hex[:16]
    url = make_url(settings.database_url).set(database=prefix).render_as_string(hide_password=False)
    engines = {}
    async with AsyncExitStack() as stack:
        for owner in archive.TABLES:
            db = prefix + "_" + owner
            await registry.execute(f'CREATE DATABASE "{db}" TEMPLATE template0')
            stack.push_async_callback(registry.execute, f'DROP DATABASE "{db}" WITH (FORCE)')
            await registry.execute(f'REVOKE ALL ON DATABASE "{db}" FROM PUBLIC')
            await registry.execute(f"""ALTER DATABASE "{db}" SET simplechat.service TO '{owner}'""")
            engine = create_async_engine(archive.database_url(url, db), hide_parameters=True)
            stack.push_async_callback(engine.dispose)
            engines[owner] = engine
        yield url, Cluster(settings, engines)


@pytest.mark.parametrize("layout", [1, 2])
async def test_previous_service_sets_restore_with_rebuilt_profiles(
    layout, registry, stores, settings, tmp_path, users, monkeypatch, chat_admin
):
    import archive

    source, target = stores
    owners = archive.LAYOUTS[layout]
    await registry.execute(
        "DELETE FROM simplechat_databases WHERE service <> ALL($1::text[])", list(owners)
    )
    vault = archive.Archive(tmp_path / "backups", tmp_path / "ledger", AESGCM(os.urandom(32)))
    if layout == 1:
        # The older message schema has no forwarding columns during reconciliation.
        await chat_admin.execute(
            "ALTER TABLE messages DROP COLUMN forward_author, DROP COLUMN origin_chat, "
            "DROP COLUMN origin_message, DROP COLUMN origin_title"
        )
        # Simulate the original five-database writer, which had no layout marker.
        original = vault.write

        def historical(name, raw):
            if name.endswith("/manifest"):
                manifest = json.loads(raw)
                manifest.pop("layout")
                raw = archive.encode(manifest)
            return original(name, raw)

        monkeypatch.setattr(vault, "write", historical)

    sid = await archive.capture(vault, settings.database_url, source)
    manifest = json.loads(vault.read(sid + "/manifest"))
    assert set(manifest["chunks"]) == set(owners)
    assert manifest.get("layout", 1) == layout
    receipt = await archive.checkpoint(vault, settings.database_url, sid)
    async with targets(registry, settings) as (address, restored):
        await archive.restore(vault, address, target, sid, receipt)
        for owner in ("profile", "inbox"):
            async with restored.engines[owner].connect() as db:
                table = archive.TABLES[owner][0]
                assert (await db.exec_driver_sql(f"SELECT count(*) FROM {table}")).scalar() == (
                    3 if owner == "profile" else 0
                )
        async with restored.engines["identity"].connect() as db:
            assert (await db.exec_driver_sql("SELECT count(*) FROM profiles")).scalar() == 3


async def test_restore_with_live_revocations(
    cluster,
    registry,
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
    response = await api.put(
        "notifications/voip-device",
        headers=auth(bob),
        json={"token": None, "device_secret": os.urandom(32).hex()},
    )
    assert response.status_code == 204
    monkeypatch.setenv("SIMPLECHAT_SAVED_MESSAGES", "1")
    saved = (await api.post("chats/saved", headers=auth(alice))).raise_for_status().json()
    note = await send(api, alice, saved, command("private note"))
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

    async with cluster.engines["chat"].begin() as db:
        await db.exec_driver_sql("""
            INSERT INTO service_outbox(owner,topic,key,kind,payload) VALUES
                ('sc_chat','notification.commands.v1',gen_random_uuid(),'push.message','{}'),
                ('sc_chat','media.commands.v1',gen_random_uuid(),'media.copy','{}'),
                ('sc_chat','media.commands.v1',gen_random_uuid(),'media.delete',
                 jsonb_build_object('upload_id',gen_random_uuid(),'private',true,'incoming',true))
        """)
    async with cluster.engines["identity"].begin() as db:
        await db.exec_driver_sql("""
            INSERT INTO service_outbox(owner,topic,key,kind,payload)
            VALUES ('sc_identity','identity.events.v1',gen_random_uuid(),'session.revoked','{}')
        """)
    async with cluster.engines["notifications"].begin() as db:
        await db.exec_driver_sql("""
            WITH device AS (
                INSERT INTO push_devices
                    (id, account_id, session_id, digest, ciphertext, channel, web_mode,
                     web_key_id, web_call_since)
                VALUES (gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 'digest',
                        'token', 'web', 'hidden', 'current', clock_timestamp())
                RETURNING session_id
            )
            INSERT INTO web_push_state(session_id, revision)
            SELECT session_id, gen_random_uuid()::text FROM device
        """)
        await db.exec_driver_sql("""
            INSERT INTO call_activities
            SELECT gen_random_uuid(),account_id,session_id,gen_random_uuid(),
                   gen_random_uuid(),gen_random_uuid(),1,digest,ciphertext,NULL,now()+interval '2 minutes'
            FROM push_devices WHERE channel = 'web'
        """)
    inbox_id = uuid4()
    job_id = uuid4()
    async with cluster.engines["media"].begin() as db:
        await db.exec_driver_sql(
            "INSERT INTO service_inbox(owner,consumer,event_id) VALUES ('sc_media','media',$1)",
            (inbox_id,),
        )
        await db.exec_driver_sql(
            """
            INSERT INTO media_jobs(id,kind,payload,available_at)
            VALUES (gen_random_uuid(),'media.copy','{}',now()+interval '1 day'),
                   ($1,'media.delete',jsonb_build_object('upload_id',gen_random_uuid(),'private',true,'incoming',true),now()+interval '1 day')
        """,
            (job_id,),
        )

    vault = archive.Archive(tmp_path / "backups", tmp_path / "ledger", AESGCM(os.urandom(32)))
    start = monotonic()
    # Keep the synthetic backlog in the source while the API changes access.
    # The publisher now uses sc_chat, so it can see these pending rows.
    async with cluster.engines["chat"].begin() as publisher:
        await publisher.exec_driver_sql(
            "SELECT pg_advisory_xact_lock(hashtextextended(current_user::text, 70156))"
        )
        ticket = (await api.post("sessions/ws-tickets", headers=auth(alice))).json()["ticket"]
        async with web_socket(app, ticket, presence=True) as events:
            assert '"ready"' in (await events.get())["text"]
            sid = await archive.capture(vault, settings.database_url, source)
            assert json.loads(vault.read(sid + "/manifest"))["layout"] == 3
        first = await archive.checkpoint(vault, settings.database_url, sid)
        assert (await api.delete(erased, headers=owner)).status_code == 200
        assert (
            await api.delete(chat + "/members/" + account(bob), headers=owner)
        ).status_code == 204
        receipt = await archive.checkpoint(vault, settings.database_url, sid)
    async with targets(registry, settings) as (url, recovered):
        with pytest.raises(ValueError, match="stale"):
            await archive.restore(vault, url, target, sid, first)
        started = monotonic()
        result = await archive.restore(vault, url, target, sid, receipt)
        assert result["assets"] == 1 and result["objects"] == 2 and result["messages"] == 2
        assert target.size("objects/" + removed_id + "/content") is None
        assert target.size("objects/" + removed_id + "/preview") is None
        for owner in ("profile", "inbox"):
            async with recovered.engines[owner].connect() as db:
                table = archive.TABLES[owner][0]
                assert (await db.exec_driver_sql(f"SELECT count(*) FROM {table}")).scalar() == (
                    3 if owner == "profile" else 0
                )
        async with recovered.engines["identity"].connect() as db:
            for table in [
                "sessions",
                "ws_tickets",
                "refresh_tokens",
                "approval_requests",
                "auth_challenges",
                "recovery_requests",
            ]:
                assert (await db.exec_driver_sql(f"SELECT count(*) FROM {table}")).scalar() == 0
            assert not (
                await db.exec_driver_sql(
                    "SELECT EXISTS(SELECT FROM service_outbox WHERE kind='session.revoked')"
                )
            ).scalar()
        async with recovered.engines["notifications"].connect() as db:
            for table in [
                "push_jobs",
                "push_devices",
                "voip_devices",
                "web_push_state",
                "call_activities",
            ]:
                assert (await db.exec_driver_sql(f"SELECT count(*) FROM {table}")).scalar() == 0
        async with recovered.engines["chat"].connect() as db:
            assert not (
                await db.exec_driver_sql(
                    "SELECT EXISTS(SELECT FROM service_outbox WHERE kind='media.copy')"
                )
            ).scalar()
            assert not (
                await db.exec_driver_sql(
                    "SELECT EXISTS(SELECT FROM service_outbox WHERE topic='notification.commands.v1')"
                )
            ).scalar()
            assert (
                await db.exec_driver_sql(
                    "SELECT count(*) FROM service_outbox WHERE owner='sc_chat' AND kind='media.delete'"
                )
            ).scalar() == 1
            assert (
                await db.exec_driver_sql(
                    "SELECT count(*) FROM messages WHERE text='removed after snapshot'"
                )
            ).scalar() == 0
        async with recovered.engines["media"].connect() as db:
            assert (
                await db.exec_driver_sql(
                    "SELECT count(*) FROM service_inbox WHERE event_id=$1", (inbox_id,)
                )
            ).scalar() == 1
            assert not (
                await db.exec_driver_sql(
                    "SELECT EXISTS(SELECT FROM media_jobs WHERE kind='media.copy')"
                )
            ).scalar()
            assert (
                await db.exec_driver_sql("SELECT count(*) FROM media_jobs WHERE id=$1", (job_id,))
            ).scalar() == 1
        monkeypatch.setenv("SIMPLECHAT_S3_BUCKET", target.bucket)
        async with (
            gateway(recovered, monkeypatch) as app,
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
            assert (await restored.get("me", headers=owner_auth)).json() == alice["profile"]
            reopened = await restored.post("chats/saved", headers=owner_auth)
            assert reopened.status_code == 200
            assert reopened.json()["membership_id"] == saved["membership_id"]
            assert reopened.json()["last_message"]["message_id"] == note["message_id"]
            private_path = "chats/" + saved["chat_id"] + "/messages"
            assert (await restored.get(private_path, headers=guest_auth)).status_code == 404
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


@pytest.mark.parametrize("later", ["none", "rename", "bio", "reservation"])
async def test_profile_checkpoint(
    later, registry, stores, settings, tmp_path, users, identity_engine
):
    import archive

    source, target = stores
    vault = archive.Archive(tmp_path / "backups", tmp_path / "ledger", AESGCM(os.urandom(32)))
    async with identity_engine.begin() as writer:
        await writer.exec_driver_sql(
            "UPDATE profiles SET username='new_alice', "
            "username_changed_at=(SELECT max(created_at) FROM accounts), bio='Привет' "
            "WHERE username='alice'"
        )
    sid = await archive.capture(vault, settings.database_url, source)
    if later != "none":
        async with identity_engine.begin() as writer:
            await writer.exec_driver_sql(
                {
                    "rename": "UPDATE profiles SET username='alice',username_changed_at=now()+interval '91 days' WHERE username='boris'",
                    "bio": "UPDATE profiles SET bio=NULL WHERE username='new_alice'",
                    "reservation": "UPDATE username_claims SET available_at=available_at+interval '1 hour' WHERE username='alice'",
                }[later]
            )
    receipt = await archive.checkpoint(vault, settings.database_url, sid)
    async with targets(registry, settings) as (address, restored):
        if later != "none":
            with pytest.raises(ValueError, match="restore rejected for identity"):
                await archive.restore(vault, address, target, sid, receipt)
            return
        await archive.restore(vault, address, target, sid, receipt)
        async with restored.engines["identity"].connect() as db:
            assert (
                await db.exec_driver_sql("SELECT bio FROM profiles WHERE username='new_alice'")
            ).scalar() == "Привет"
            assert (
                await db.exec_driver_sql(
                    "SELECT available_at > now() FROM username_claims WHERE username='alice'"
                )
            ).scalar()
        for owner, table in (("profile", "public_profiles"), ("chat", "chat_profiles")):
            async with restored.engines[owner].connect() as db:
                assert (
                    await db.exec_driver_sql(
                        f"SELECT profile_version FROM {table} WHERE username='new_alice'"
                    )
                ).scalar() == 2


@pytest.mark.parametrize("later", ["none", "pause", "quota", "spent"])
async def test_invite_checkpoint(
    later, registry, stores, settings, tmp_path, admin, api, users, identity_engine
):
    import archive

    alice, bob = users
    source, target = stores
    vault = archive.Archive(tmp_path / "backups", tmp_path / "ledger", AESGCM(os.urandom(32)))

    async def grant(user, version, enabled=True, quota=5):
        body = {
            "expected_version": version,
            "enabled": enabled,
            "quota": quota,
            "username": user["profile"]["username"],
        }
        response = await api.put("invites/grants/" + account(user), headers=auth(admin), json=body)
        return response.raise_for_status().json()["version"]

    async def pause():
        response = await api.put(
            "invites/policy",
            headers=auth(admin),
            json={"issuance_enabled": False, "expected_version": 1},
        )
        response.raise_for_status()

    alice_version = await grant(alice, 0)
    bob_version = await grant(bob, 0)
    await grant(bob, bob_version, enabled=False)
    issued = await api.post(
        "invites", headers=auth(alice), json={"max_uses": 3, "request_id": str(uuid4())}
    )
    invitation = issued.raise_for_status().json()
    (await test_api.register(api, invitation["code"], "carol")).raise_for_status()
    if later == "none":
        await pause()

    sid = await archive.capture(vault, settings.database_url, source)
    if later == "pause":
        await pause()
    elif later == "quota":
        await grant(alice, alice_version, quota=4)
    elif later == "spent":
        # Isolate seat accounting from the separate guard on changed profiles.
        # Both DB states are internally consistent but differ on who spent a seat.
        async with identity_engine.begin() as db:
            await db.exec_driver_sql(
                "UPDATE invite_redemptions SET invite_id=$1 WHERE account_id=$2",
                (invitation["invite_id"], account(bob)),
            )
            await db.exec_driver_sql(
                "UPDATE invites SET uses=(SELECT count(*) FROM invite_redemptions "
                "WHERE invite_id=invites.id)"
            )
            await db.exec_driver_sql("UPDATE invite_grants SET used=2 WHERE enabled")

    receipt = await archive.checkpoint(vault, settings.database_url, sid)
    async with targets(registry, settings) as (address, restored):
        if later != "none":
            with pytest.raises(ValueError, match="restore rejected for identity"):
                await archive.restore(vault, address, target, sid, receipt)
            return
        await archive.restore(vault, address, target, sid, receipt)
        async with restored.engines["identity"].connect() as db:
            assert (
                await db.exec_driver_sql("SELECT issuance_enabled,version FROM invite_policy")
            ).one() == (False, 2)
            assert (
                await db.exec_driver_sql(
                    "SELECT enabled,used,quota FROM invite_grants ORDER BY enabled"
                )
            ).all() == [(False, 0, 5), (True, 1, 5)]
            assert (
                await db.exec_driver_sql(
                    "SELECT i.uses, i.revoked_at IS NOT NULL, a.actor_id, a.details->>'reason' "
                    "FROM invites i JOIN invite_audit a ON a.invite_id=i.id "
                    "WHERE i.id=$1 AND a.action='revoked'",
                    (invitation["invite_id"],),
                )
            ).one() == (1, True, None, "restore")
            await db.exec_driver_sql("SELECT sc_verify_invites()")


async def test_credentials_changed_since_backup_roll_back_import(
    registry,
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
    async with targets(registry, settings) as (target_url, recovered):
        with pytest.raises(ValueError, match="restore rejected"):
            await archive.restore(vault, target_url, target, sid, receipt)
        for engine in recovered.engines.values():
            async with engine.connect() as db:
                assert not (
                    await db.exec_driver_sql(
                        "SELECT EXISTS(SELECT FROM pg_tables WHERE schemaname='public')"
                    )
                ).scalar()
