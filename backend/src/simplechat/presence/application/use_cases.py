from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from simplechat.presence.application.ports import PresencePeers, PresenceSignals, PresenceStore
from simplechat.shared.ports import Clock

LEASE = timedelta(seconds=30)


@dataclass(frozen=True, slots=True)
class PresenceSnapshot:
    server_time: datetime
    by_chat: dict[UUID, datetime | None]


@dataclass(slots=True)
class PresenceService:
    store: PresenceStore
    contacts: PresencePeers
    signals: PresenceSignals
    clock: Clock

    async def visible(self, actor: UUID) -> PresenceSnapshot:
        peers = await self.contacts.presence_peers(actor)
        now = self.clock.now()
        states = await self.store.snapshot(set(peers.values()), now - LEASE)
        return PresenceSnapshot(
            now, {chat: states[peer] for chat, peer in peers.items() if peer in states}
        )

    async def _notify(self, account: UUID) -> None:
        peers = await self.contacts.presence_peers(account)
        await self.signals.presence_changed(set(peers.values()))

    async def connect(self, account: UUID, connection: UUID, confirmed_at: datetime) -> bool:
        now = self.clock.now()
        # A request queued before a disconnect must not reopen an expired lease.
        if not now - LEASE < confirmed_at <= now + timedelta(seconds=5):
            return False
        changed = await self.store.connect(account, connection, min(confirmed_at, now), now - LEASE)
        if changed:
            await self._notify(account)
        return changed is not None

    async def renew(self, connections: set[UUID]) -> set[UUID]:
        now = self.clock.now()
        return await self.store.renew_many(connections, now, now - LEASE)

    async def disconnect(self, connection: UUID, *, lost: bool) -> None:
        now = self.clock.now()
        account = await self.store.disconnect(connection, None if lost else now, now - LEASE)
        if account:
            await self._notify(account)

    async def expire(self) -> bool:
        expired = await self.store.expire(self.clock.now() - LEASE)
        if expired is None:
            return False
        await self._notify(expired)
        return True
