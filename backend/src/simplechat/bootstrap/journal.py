"""Persist replayable chat changes and their delivery hints together."""

from typing import cast
from uuid import UUID

from sqlalchemy import Table, bindparam, insert
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap.transport import Outbox
from simplechat.conversations.application.ports.outbound.groups import MembershipChange
from simplechat.sync.infrastructure.persistence.journal import PostgresChangeJournal
from simplechat.sync.infrastructure.persistence.models import ChatEventRow

# Keep the change and its hint in a single database round trip. A top-level
# Outbox INSERT also preserves the publisher's after-commit wakeup.
_APPEND = (
    insert(cast(Table, Outbox.__table__))
    .inline()
    .values(
        topic=bindparam("event_topic"),
        key=bindparam("chat"),
        kind="chat.changed",
        payload=bindparam("hint"),
    )
    .add_cte(
        insert(cast(Table, ChatEventRow.__table__))
        .values(
            chat_id=bindparam("chat"),
            seq=bindparam("position"),
            kind=bindparam("event_kind"),
            entity_id=bindparam("entity"),
            membership_action=bindparam("action"),
            subject_membership_id=bindparam("subject"),
        )
        .cte("journal")
    )
)


class ServiceJournal(PostgresChangeJournal):
    def __init__(self, session: AsyncSession, service: str) -> None:
        super().__init__(session)
        self.topic = f"{service}.events.v1"

    async def append(
        self,
        chat_id: UUID,
        seq: int,
        kind: str,
        entity_id: UUID,
        *,
        membership: MembershipChange | None = None,
    ) -> None:
        self._require_transaction()
        await self._session.flush()
        await self._session.execute(
            _APPEND,
            {
                "event_topic": self.topic,
                "chat": chat_id,
                "position": seq,
                "event_kind": kind,
                "entity": entity_id,
                "action": membership.action if membership else None,
                "subject": membership.subject_membership_id if membership else None,
                "hint": {"seq": seq, "kind": kind, "entity_id": str(entity_id)},
            },
        )
        if membership and membership.recipients:
            await self._session.execute(
                insert(Outbox),
                [
                    dict(
                        topic="notification.commands.v1",
                        key=account,
                        kind="push.membership",
                        payload={"membership_id": str(mid), "membership_seq": seq},
                    )
                    for account, mid in membership.recipients.items()
                ],
            )

    async def user_changed(self, account_id: UUID) -> None:
        await self.users_changed({account_id})

    async def users_changed(self, account_ids: set[UUID]) -> None:
        self._require_transaction()
        if account_ids:
            await self._session.execute(
                insert(Outbox),
                [
                    dict(topic=self.topic, key=account_id, kind="user.changed", payload={})
                    for account_id in account_ids
                ],
            )
