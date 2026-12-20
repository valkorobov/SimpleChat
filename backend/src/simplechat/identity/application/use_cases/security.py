from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

from simplechat.identity.application.ports.inbound.security import SecurityPage, SecurityPreview
from simplechat.identity.application.ports.outbound.security import PersonalChanges, SecurityStore
from simplechat.identity.domain.security import RETENTION, SecurityEvent
from simplechat.identity.domain.sessions import DeviceInfo, Session
from simplechat.shared.errors import AppError
from simplechat.shared.ports import Clock, UnitOfWork


def _without_network(event: SecurityEvent) -> SecurityEvent:
    return replace(event, device=replace(event.device, ip=None, region=None))


@dataclass(slots=True)
class SecurityService:
    uow: UnitOfWork
    store: SecurityStore
    changes: PersonalChanges
    clock: Clock

    async def record(
        self,
        account_id: UUID,
        kind: str,
        now: datetime,
        session_id: UUID | None,
        device: DeviceInfo,
    ) -> None:
        # Participate in the caller's transaction, including the notification.
        await self.store.append(account_id, kind, now, session_id, device)
        await self.changes.user_changed(account_id)

    async def preview(self, account_id: UUID) -> SecurityPreview | None:
        async with self.uow.transaction(snapshot=True):
            return await self.store.preview(account_id, self.clock.now() - RETENTION)

    async def events(
        self, session: Session, important: bool, before: int | None, limit: int
    ) -> SecurityPage:
        async with self.uow.transaction(snapshot=True):
            cutoff = self.clock.now() - RETENTION
            events = await self.store.page(session.account_id, cutoff, important, before, limit + 1)
            position, unread = await self.store.read_position(session.account_id, cutoff)
            items = [_without_network(event) for event in events[:limit]]
            return SecurityPage(
                items, items[-1].id if len(events) > limit else None, unread, position
            )

    async def detail(self, session: Session, event_id: int) -> SecurityEvent:
        async with self.uow.transaction(snapshot=True):
            now = self.clock.now()
            event = await self.store.get(session.account_id, now - RETENTION, event_id)
            if event is None:
                raise AppError("security_event_not_found", 404)
            if session.restricted(now) and event.session_id != session.session_id:
                return _without_network(event)
            return event

    async def mark_read(self, session: Session, event_id: int) -> None:
        async with self.uow.transaction():
            account_id = session.account_id
            event = await self.store.get(account_id, self.clock.now() - RETENTION, event_id)
            if event is None or not event.important:
                raise AppError("security_event_not_found", 404)
            if await self.store.advance(account_id, event_id):
                await self.changes.user_changed(account_id)
