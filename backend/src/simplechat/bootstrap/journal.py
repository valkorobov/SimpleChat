"""Persist replayable chat changes and their delivery hints together."""

from uuid import UUID

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap.transport import Outbox, emit
from simplechat.sync.infrastructure.persistence.journal import PostgresChangeJournal
from simplechat.sync.infrastructure.persistence.models import ChatEventRow


class ServiceJournal(PostgresChangeJournal):
    def __init__(self, session: AsyncSession, service: str) -> None:
        super().__init__(session)
        self.topic = f"{service}.events.v1"

    async def append(self, chat_id: UUID, seq: int, kind: str, entity_id: UUID) -> None:
        self._require_transaction()
        self._session.add(ChatEventRow(chat_id=chat_id, seq=seq, kind=kind, entity_id=entity_id))
        await self._session.flush()
        await emit(
            self._session,
            self.topic,
            chat_id,
            "chat.changed",
            {"seq": seq, "kind": kind, "entity_id": str(entity_id)},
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
