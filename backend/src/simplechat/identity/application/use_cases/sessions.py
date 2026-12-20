from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import UUID

from simplechat.identity.application.ports.inbound.sessions import Pair, SessionDevice, SessionList
from simplechat.identity.application.ports.outbound.security import SecurityRecorder
from simplechat.identity.application.ports.outbound.sessions import Secrets, SessionStore
from simplechat.identity.domain.sessions import (
    ACCESS_TTL,
    NEW_SESSION_RESTRICTION,
    RETRY_TTL,
    TICKET_TTL,
    Client,
    DeviceInfo,
    PriorOperation,
    Rotation,
    Session,
    rotation_policy,
)
from simplechat.shared.errors import AppError
from simplechat.shared.ports import Clock, Ids, UnitOfWork


def denied() -> AppError:
    return AppError("invalid_session", 401)


@dataclass(slots=True)
class SessionService:
    uow: UnitOfWork
    store: SessionStore
    secrets: Secrets
    clock: Clock
    ids: Ids
    security: SecurityRecorder | None = None

    async def create(
        self,
        account_id: UUID,
        client: Client,
        *,
        device: DeviceInfo | None = None,
        registration: bool = False,
    ) -> Pair:
        async with self.uow.transaction():
            return await self.issue(account_id, client, device=device, registration=registration)

    async def issue(
        self,
        account_id: UUID,
        client: Client,
        *,
        device: DeviceInfo | None = None,
        registration: bool = False,
        approved: bool = False,
    ) -> Pair:
        """Issue in the same transaction that verified the final factor."""
        now = self.clock.now()
        session = Session(
            session_id=self.ids.new(),
            account_id=account_id,
            client=client,
            generation=1,
            last_user_activity_at=now,
            access_expires_at=now + ACCESS_TTL,
            revoked_at=None,
            created_at=now,
            device=device or DeviceInfo(client, None, None, None),
            restricted_until=None if registration or approved else now + NEW_SESSION_RESTRICTION,
        )
        access, refresh = self.secrets.generate(), self.secrets.generate()
        await self.store.create(session, self.secrets.digest(access), self.secrets.digest(refresh))
        if self.security is not None:
            await self.security.record(
                account_id,
                "registration" if registration else "login",
                now,
                session.session_id,
                session.device,
            )
        return Pair(
            session.session_id, session.account_id, session.access_expires_at, access, refresh
        )

    async def resolve(
        self,
        access_token: str,
        client: Client,
        *,
        activity: bool = False,
        expected_id: UUID | None = None,
        ip: str | None = None,
    ) -> Session:
        async with self.uow.transaction():
            session = await self.store.access(self.secrets.digest(access_token))
            now = self.clock.now()
            if session is None or session.client != client or not session.active(now):
                raise denied()
            if expected_id is not None and session.session_id != expected_id:
                raise denied()
            if activity and now - session.last_user_activity_at >= timedelta(minutes=1):
                await self.store.touch(session.session_id, now, ip)
            return session

    async def refresh(
        self,
        refresh_token: str,
        client: Client,
        request_id: UUID,
        *,
        expected_id: UUID | None = None,
        ip: str | None = None,
    ) -> Pair:
        async with self.uow.transaction():
            found = await self.store.lock_rotation(self.secrets.digest(refresh_token))
            now = self.clock.now()
            if not found:
                raise denied()
            session, presented, previous = found
            if session.client != client or not session.live(now):
                raise denied()

            sid = session.session_id
            if expected_id is not None and sid != expected_id:
                raise denied()
            decision = rotation_policy(session.generation, presented, previous, request_id, now)
            if decision == Rotation.RETRY and previous is not None:
                access, refresh = self.secrets.unseal(sid, request_id, previous.ciphertext)
                return Pair(sid, session.account_id, session.access_expires_at, access, refresh)
            if decision == Rotation.STALE:
                raise AppError("stale_refresh_request", 409)
            if decision == Rotation.ISSUE:
                access, refresh = self.secrets.generate(), self.secrets.generate()
                op = PriorOperation(
                    request_id, now + RETRY_TTL, self.secrets.seal(sid, request_id, access, refresh)
                )
                await self.store.rotate(
                    session,
                    now,
                    self.secrets.digest(access),
                    now + ACCESS_TTL,
                    self.secrets.digest(refresh),
                    op,
                )
                return Pair(sid, session.account_id, now + ACCESS_TTL, access, refresh)
            # A replay must commit the revocation before reporting the error.
            await self.store.revoke(sid, now)
            if self.security is not None:
                await self.security.record(
                    session.account_id,
                    "refresh_reuse",
                    now,
                    sid,
                    replace(session.device, ip=ip, region=None),
                )
        raise denied()

    async def _owned_sessions(
        self, actor: Session, *, ids: set[UUID] | None = None, lock: bool = False
    ) -> tuple[Session, dict[UUID, Session], datetime]:
        rows = await self.store.live_sessions(
            actor.account_id, self.clock.now(), ids=ids, lock=lock
        )
        # Authentication and this transaction are separate. Check again after
        # waiting for locks in case the caller was revoked or rotated meanwhile.
        now = self.clock.now()
        owned = {s.session_id: s for s in rows if s.live(now)}
        current = owned.get(actor.session_id)
        if current is None or current.generation != actor.generation or not current.active(now):
            raise denied()
        return current, owned, now

    async def invalidate(self, account_id: UUID) -> None:
        now = self.clock.now()
        for row in await self.store.live_sessions(account_id, now, lock=True):
            await self.store.revoke(row.session_id, now)

    async def renew(self, actor: Session) -> Pair:
        current, owned, now = await self._owned_sessions(actor, lock=True)
        for sid in owned:
            if sid != actor.session_id:
                await self.store.revoke(sid, now)
        access, refresh = self.secrets.generate(), self.secrets.generate()
        expires = now + ACCESS_TTL
        # A security change must also invalidate any previous retry envelope.
        await self.store.rotate(
            current,
            now,
            self.secrets.digest(access),
            expires,
            self.secrets.digest(refresh),
            PriorOperation(self.ids.new(), now, b""),
        )
        return Pair(current.session_id, current.account_id, expires, access, refresh)

    async def devices(self, session: Session) -> SessionList:
        async with self.uow.transaction(snapshot=True):
            current, owned, now = await self._owned_sessions(session)
        items = []
        for row in owned.values():
            is_current = row.session_id == current.session_id
            show_network = is_current or not current.restricted(now)
            items.append(
                SessionDevice(
                    session_id=row.session_id,
                    client=row.client,
                    device_name=row.device.device_name,
                    os=row.device.os,
                    version=row.device.version,
                    created_at=row.created_at,
                    last_user_activity_at=row.last_user_activity_at,
                    ip=row.device.ip if show_network else None,
                    region=row.device.region if show_network else None,
                    restricted_until=row.restricted_until if row.restricted(now) else None,
                    is_current=is_current,
                )
            )
        items.sort(key=lambda item: (item.is_current, item.last_user_activity_at), reverse=True)
        return SessionList(items, now)

    async def revoke(
        self, session: Session, target_id: UUID | None, *, ip: str | None = None
    ) -> None:
        """A missing target denotes all other live sessions, never the caller."""
        async with self.uow.transaction():
            await self.revoke_locked(session, target_id, ip=ip)

    async def revoke_locked(
        self,
        session: Session,
        target_id: UUID | None,
        *,
        ip: str | None = None,
        confirmed: bool = False,
    ) -> None:
        ids = None if target_id is None else {session.session_id, target_id}
        current, owned, now = await self._owned_sessions(session, ids=ids, lock=True)
        logout = current.session_id == target_id
        if not logout and current.restricted(now):
            raise AppError("session_restricted", 403)
        if (
            not logout
            and not confirmed
            and await self.store.requires_proof(session.account_id, now)
        ):
            raise AppError("reauth_required", 403)
        if target_id is None:
            del owned[current.session_id]
        elif target_id not in owned:
            raise AppError("session_not_found", 404)
        else:
            owned = {target_id: owned[target_id]}
        for sid, target in owned.items():
            await self.store.revoke(sid, now)
            if self.security is not None:
                # A remote target can have been offline for nearly 90 days.
                # Never copy its old IP into a new 90-day journal entry.
                await self.security.record(
                    current.account_id,
                    "logout" if logout else "session_revoked",
                    now,
                    sid,
                    replace(target.device, ip=ip if logout else None, region=None),
                )

    async def ticket(self, session: Session) -> str:
        secret = self.secrets.generate()
        async with self.uow.transaction():
            current, _, now = await self._owned_sessions(
                session, ids={session.session_id}, lock=True
            )
            await self.store.add_ticket(current, self.secrets.digest(secret), now + TICKET_TTL)
        return secret

    async def consume(self, ticket: str, client: Client) -> Session:
        async with self.uow.transaction():
            now = self.clock.now()
            session = await self.store.take_ticket(self.secrets.digest(ticket), now)
            if session is None or session.client != client or not session.active(now):
                raise denied()
            return session

    async def active_batch(self, ids: set[UUID]) -> set[tuple[UUID, UUID, int]]:
        async with self.uow.transaction():
            return await self.store.active_batch(ids, self.clock.now())

    async def active(self, account_id: UUID, session_id: UUID, generation: int) -> bool:
        async with self.uow.transaction():
            session = await self.store.find(session_id)
            return (
                session is not None
                and session.account_id == account_id
                and session.generation == generation
                and session.active(self.clock.now())
            )
