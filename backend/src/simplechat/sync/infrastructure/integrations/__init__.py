from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from uuid import UUID

from simplechat.conversations.application.ports.inbound import ChatAccess
from simplechat.identity.application.ports.inbound.sessions import Sessions
from simplechat.shared.errors import AppError
from simplechat.shared.ports import UnitOfWork
from simplechat.sync.application.ports.outbound import Grant

AccessScope = tuple[Sessions, ChatAccess, UnitOfWork]


@dataclass(slots=True)
class SocketAccessAdapter:
    # Each check borrows a new session. An idle socket must not hold a DB connection.
    scope: Callable[[], AbstractAsyncContextManager[AccessScope]]

    async def consume(self, ticket: str, web: bool) -> Grant:
        async with self.scope() as (sessions, _, _uow):
            session = await sessions.consume(ticket, "web" if web else "ios")
            return Grant(session.account_id, session.session_id, session.generation)

    async def active(self, grant: Grant) -> bool:
        async with self.scope() as (sessions, _, _uow):
            return await sessions.active(grant.account_id, grant.session_id, grant.generation)

    async def member(self, grant: Grant, chat_id: UUID) -> bool:
        async with self.scope() as (_, chats, uow), uow.transaction(snapshot=True):
            try:
                await chats.authorize(grant.account_id, chat_id, None, write=False)
            except AppError as error:
                if error.code == "chat_not_found":
                    return False
                raise
            return True
