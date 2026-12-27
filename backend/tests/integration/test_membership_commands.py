"""Membership push commands are committed with their source events in Chat."""

from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text

from simplechat.bootstrap.journal import ServiceJournal
from simplechat.bootstrap.services import Services
from simplechat.bootstrap.transport import Outbox
from tests.integration import test_api
from tests.integration.stack import Cluster
from tests.integration.test_api import Session, invite, register
from tests.integration.test_groups import account, group, join, membership, offer

pytestmark = pytest.mark.integration
api = test_api.api
admin = test_api.admin
users = test_api.users


async def test_join_and_removal_notify_only_other_unmuted_members(
    cluster: Cluster, api: AsyncClient, users: tuple[Session, Session], admin: Session
) -> None:
    alice, boris = users
    muted = (await register(api, await invite(api, admin), "carol")).raise_for_status().json()
    owner = await group(api, alice)
    observer = await join(api, alice, owner, admin)
    quiet = await join(api, alice, owner, muted)
    invitation = await offer(api, alice, owner, boris)
    chat_id = UUID(owner["chat_id"])
    owner_id, observer_id, subject = map(UUID, (account(alice), account(admin), account(boris)))
    owner_mid, observer_mid = UUID(owner["membership_id"]), UUID(observer["membership_id"])
    iid = UUID(invitation["invite_id"])
    prefs = f"chats/{chat_id}/preferences"
    (
        await api.patch(prefs, headers=membership(muted, quiet), json={"muted": True})
    ).raise_for_status()
    (
        await api.patch(prefs, headers=membership(admin, observer), json={"archived": True})
    ).raise_for_status()

    # Call Chat directly so the test gateway doesn't drain the outbox between operations.
    async with cluster.database("chat")() as db:
        groups = Services(db, cluster.config("chat")).groups
        joined = await groups.accept(subject, iid)
        assert (await groups.accept(subject, iid)).membership_id == joined.membership_id
        await groups.role(owner_id, chat_id, owner_mid, observer_id, "admin")
        await groups.remove(observer_id, chat_id, observer_mid, subject)
        await groups.remove(observer_id, chat_id, observer_mid)

        # A retry, role change and voluntary departure do not trigger commands.
        commands = await db.scalars(
            select(Outbox).where(Outbox.topic == "notification.commands.v1").order_by(Outbox.id)
        )
        seq = joined.last_event_seq
        assert [(row.kind, row.key, row.payload) for row in commands] == [
            (
                "push.membership",
                observer_id,
                {"membership_id": str(observer_mid), "membership_seq": seq},
            ),
            (
                "push.membership",
                owner_id,
                {"membership_id": str(owner_mid), "membership_seq": seq + 2},
            ),
        ]
        events = await db.execute(
            text("""
                SELECT seq, membership_action, subject_membership_id FROM chat_events
                WHERE chat_id=:chat AND entity_id=:subject AND kind='membership.changed'
                ORDER BY seq
            """),
            {"chat": chat_id, "subject": subject},
        )
        assert events.all() == [
            (seq, "joined", joined.membership_id),
            (seq + 2, "removed", joined.membership_id),
        ]
        assert not await db.scalar(text("SELECT EXISTS (SELECT FROM messages)"))


async def test_failed_join_rolls_back_membership_event_and_command(
    cluster: Cluster,
    api: AsyncClient,
    users: tuple[Session, Session],
    admin: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice, boris = users
    owner = await group(api, alice)
    await join(api, alice, owner, admin)
    invitation = await offer(api, alice, owner, boris)

    async def fail_after_append(*args: object) -> None:
        raise RuntimeError("forced rollback")

    monkeypatch.setattr(ServiceJournal, "user_changed", fail_after_append)
    async with cluster.database("chat")() as db:
        groups = Services(db, cluster.config("chat")).groups
        subject = UUID(account(boris))
        with pytest.raises(RuntimeError, match="forced rollback"):
            await groups.accept(subject, UUID(invitation["invite_id"]))
        assert not await db.scalar(
            text("SELECT EXISTS (SELECT FROM memberships WHERE account_id=:user)"),
            {"user": subject},
        )
        assert not await db.scalar(
            text("SELECT EXISTS (SELECT FROM chat_events WHERE entity_id=:user)"),
            {"user": subject},
        )
        assert not await db.scalar(text("SELECT EXISTS (SELECT FROM service_outbox)"))
