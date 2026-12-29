"""Crash windows between commit, broker acknowledgement and offset commit."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from simplechat.bootstrap.directory import ChatProfile, Directory, project
from simplechat.bootstrap.transport import Event, Inbox, Outbox, apply_once, emit, publish_batch

pytestmark = pytest.mark.integration


class Broker:
    def __init__(self) -> None:
        self.records = []
        self.fail_at = 2

    async def send(self, topic, record, *, key, headers):
        data = json.loads(record)
        assert data["topic"] == topic and data["key"].encode() == key
        self.records.append(data)
        ack = asyncio.get_running_loop().create_future()
        if len(self.records) == self.fail_at:
            ack.set_exception(TimeoutError())
        else:
            ack.set_result(None)
        return ack


async def test_outbox_rollback_and_unacknowledged_batch_replay(engine: AsyncEngine) -> None:
    db = async_sessionmaker(engine, expire_on_commit=False)
    chat = uuid4()
    async with db() as session:
        with pytest.raises(RuntimeError):
            await emit(session, "chat.events.v1", chat, "chat.changed", {})
        async with session.begin():
            await emit(session, "chat.events.v1", chat, "chat.changed", {"seq": 99})
            await session.rollback()

    async with db.begin() as session:
        for i in (1, 2):
            await emit(session, "chat.events.v1", chat, "chat.changed", {"seq": i})
    broker = Broker()
    with pytest.raises(TimeoutError):
        await publish_batch(db, broker)
    async with db.begin() as session:
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 2
    assert await publish_batch(db, broker) == 2
    assert await publish_batch(db, broker) == 0
    assert [r["payload"]["seq"] for r in broker.records] == [1, 2, 1, 2]
    assert broker.records[:2] == broker.records[2:]
    assert broker.records[0]["event_id"] != broker.records[1]["event_id"]


async def test_outbox_preserves_existing_trace_when_exporter_is_off(engine: AsyncEngine) -> None:
    db = async_sessionmaker(engine, expire_on_commit=False)
    parent = f"00-{'ab' * 16}-{'cd' * 8}-01"
    async with db.begin() as session:
        await session.execute(
            text("SELECT set_config('simplechat.traceparent', :p, true)"), {"p": parent}
        )
        await emit(session, "chat.events.v1", uuid4(), "chat.changed", {"seq": 1})
    async with db.begin() as session:
        await emit(session, "chat.events.v1", uuid4(), "chat.changed", {"seq": 2})

    class Recorder(Broker):
        async def send(self, topic, record, *, key, headers):
            expected = [("traceparent", parent.encode())] if not self.records else []
            assert headers == expected
            return await super().send(topic, record, key=key, headers=headers)

    broker = Recorder()
    broker.fail_at = None
    assert await publish_batch(db, broker) == 2


async def test_batch_waits_for_every_ack_before_deleting(engine: AsyncEngine) -> None:
    db = async_sessionmaker(engine, expire_on_commit=False)
    chat = uuid4()
    async with db.begin() as session:
        for seq in range(3):
            await emit(session, "chat.events.v1", chat, "chat.changed", {"seq": seq})
    acks = []
    sent = asyncio.Event()

    class DelayedBroker:
        async def send(self, topic, record, *, key, headers):
            assert json.loads(record)["payload"]["seq"] == len(acks)
            ack = asyncio.get_running_loop().create_future()
            acks.append(ack)
            if len(acks) == 3:
                sent.set()
            return ack

    async with asyncio.timeout(5):
        publication = asyncio.create_task(publish_batch(db, DelayedBroker()))
        await sent.wait()
        # The fast empty check must never let a second publisher bypass the lock.
        assert await publish_batch(db, DelayedBroker()) == 0
        assert len(acks) == 3
        acks[2].set_result(None)
        acks[0].set_result(None)
        async with db.begin() as session:
            assert await session.scalar(select(func.count()).select_from(Outbox)) == 3
        assert not publication.done()
        acks[1].set_result(None)
        assert await publication == 3
        async with db.begin() as session:
            assert not await session.scalar(select(func.count()).select_from(Outbox))


async def test_inbox_atomic_with_projection_and_stale_event(engine: AsyncEngine) -> None:
    db = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    uid = uuid4()

    def change(name, at, version):
        return Event(
            uuid4(),
            "identity.events.v1",
            uid,
            "profile.changed",
            {"username": "simplechat", "display_name": name, "profile_version": version},
            at,
        )

    event = change("Current", now, 2)
    group = "chat.profiles.v1"

    async def crash(session: AsyncSession, event: Event) -> None:
        await project(session, event)
        raise TimeoutError

    with pytest.raises(TimeoutError):
        await apply_once(db, group, crash, event)
    async with db.begin() as session:
        assert not await session.get(ChatProfile, uid)
        assert not await session.get(Inbox, (group, event.event_id))
    await apply_once(db, group, project, event)
    await apply_once(db, group, crash, event)
    await apply_once(db, group, project, change("Older", now + timedelta(seconds=1), 1))
    async with db.begin() as session:
        assert (await Directory(session).profiles({uid}))[uid].display_name == "Current"
        assert await session.scalar(select(func.count()).select_from(Inbox)) == 2


async def test_first_contact_before_registration_event(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = async_sessionmaker(engine, expire_on_commit=False)
    uid = uuid4()
    calls = 0
    async with db() as session:

        async def resolve(service, path, body):
            nonlocal calls
            calls += 1
            assert not session.in_transaction()
            assert (service, path, body) == (
                "identity",
                "/internal/profiles/snapshot",
                {"ids": {uid}},
            )
            return [dict(account_id=uid, username="alice", display_name="Alice", profile_version=2)]

        monkeypatch.setattr("simplechat.bootstrap.directory.post", resolve)
        directory = Directory(session)
        await directory.prepare({uid})
        await directory.prepare({uid})
        assert calls == 1
        async with session.begin():
            assert (await directory.profiles({uid}))[uid].display_name == "Alice"


async def test_row_visibility_between_mailbox_owners(engine: AsyncEngine) -> None:
    # Transaction-scoped test role, independent of the cluster's provisioned users.
    role = "mailbox_test_" + uuid4().hex
    async with engine.connect() as conn, conn.begin() as tx:
        await conn.execute(text(f"CREATE ROLE {role}"))
        await conn.execute(text(f"GRANT SELECT, INSERT, DELETE ON service_outbox TO {role}"))
        await conn.execute(
            text(
                "INSERT INTO service_outbox(topic,key,kind,payload) VALUES ('chat.events.v1',gen_random_uuid(),'user.changed','{}')"
            )
        )
        await conn.execute(text(f"SET LOCAL ROLE {role}"))
        assert not await conn.scalar(select(func.count()).select_from(Outbox))
        await conn.execute(text("DELETE FROM service_outbox"))
        await conn.execute(text("RESET ROLE"))
        assert await conn.scalar(select(func.count()).select_from(Outbox)) == 1
        await tx.rollback()


async def test_migration_seeds_public_profiles_and_publishes_changes(
    settings, alembic_config
) -> None:
    from alembic import command
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(settings.database_url)
    account = uuid4()

    def migrate(conn, revision):
        alembic_config.attributes["connection"] = conn
        command.upgrade(alembic_config, revision)

    try:
        async with engine.begin() as conn:
            await conn.run_sync(migrate, "0014")
            await conn.execute(
                text(
                    "INSERT INTO accounts(id,login,created_at) VALUES (:id,'private_login',now())"
                ),
                {"id": account},
            )
            await conn.execute(
                text(
                    "INSERT INTO profiles(account_id,username,display_name) VALUES (:id,'alice','Alice')"
                ),
                {"id": account},
            )
            await conn.run_sync(migrate, "head")
            assert (
                await conn.scalar(
                    select(ChatProfile.display_name).where(ChatProfile.account_id == account)
                )
                == "Alice"
            )
            assert not await conn.scalar(select(func.count()).select_from(Outbox))
            await conn.execute(text("SET LOCAL simplechat.service='identity'"))
            await conn.execute(
                text("UPDATE profiles SET display_name = 'Alicia' WHERE account_id=:id"),
                {"id": account},
            )
            row = (
                await conn.execute(select(Outbox.topic, Outbox.key, Outbox.kind, Outbox.payload))
            ).one()
            assert tuple(row) == (
                "identity.events.v1",
                account,
                "profile.changed",
                {"username": "alice", "display_name": "Alicia"},
            )
    finally:
        await engine.dispose()
