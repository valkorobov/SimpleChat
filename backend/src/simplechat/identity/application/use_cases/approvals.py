import secrets
from dataclasses import dataclass
from uuid import UUID

from simplechat.identity.application.ports.inbound.sessions import Pair
from simplechat.identity.application.use_cases.factors import FactorService
from simplechat.identity.domain.approvals import Approval, Entry, Queue, Review
from simplechat.identity.domain.factors import Options, Proof
from simplechat.identity.domain.recovery import digest
from simplechat.identity.domain.sessions import Client, Session
from simplechat.shared.errors import AppError


def closed() -> AppError:
    return AppError("approval_closed", 403)


@dataclass(slots=True)
class ApprovalService:
    factors: FactorService

    async def queue(self, session: Session) -> Queue:
        f = self.factors
        async with f.uow.transaction():
            state = await f.store.lock(session.account_id)
            await f.sessions._owned_sessions(session, ids={session.session_id}, lock=True)
            return Queue(
                state.approval,
                await f.approvals.queue(state.account_id, state.version, f.clock.now()),
            )

    async def revoke(self, actor: Session, target: UUID | None, proof: Proof) -> None:
        f = self.factors
        async with f.uow.transaction():
            if target == actor.session_id:
                raise AppError("invalid_target", 422)
            await f.authorize(actor, "revoke", target, proof)
            await f.sessions.revoke_locked(actor, target, confirmed=True)

    async def review(self, actor: Session) -> Review | None:
        f = self.factors
        async with f.uow.transaction():
            await f.store.lock(actor.account_id)
            await f.sessions._owned_sessions(actor, ids={actor.session_id}, lock=True)
            return await f.approvals.review(actor.account_id)

    async def save_review(self, actor: Session, review: Review, finish: bool) -> None:
        f = self.factors
        async with f.uow.transaction():
            await f._active(actor)
            current = await f.approvals.review(actor.account_id)
            if not current or current.id != review.id:
                raise AppError("review_closed", 409)
            checked = set(review.done)
            if (
                len(checked) != len(review.done)
                or not checked.issubset(range(4))
                or (finish and len(checked) != 4)
            ):
                raise AppError("invalid_review", 422)
            await f.approvals.save_review(actor.account_id, review, finish)
            if finish:
                await f.security.record(
                    actor.account_id,
                    "emergency_completed",
                    f.clock.now(),
                    actor.session_id,
                    actor.device,
                )

    async def lift(self, session: Session) -> Approval:
        f = self.factors
        async with f.uow.transaction():
            state = await f.store.lock(session.account_id)
            current, _, now = await f.sessions._owned_sessions(
                session, ids={session.session_id}, lock=True
            )
            if not current.restricted(now) or not any(
                k.trusted for k in await f.store.keys(state.account_id)
            ):
                raise AppError("lift_unavailable", 409)
            for request in await f.approvals.queue(state.account_id, state.version, now):
                if request.session_id == session.session_id:
                    return request
            return await f.request(state, current.client, current.device, "", current.session_id)

    async def _current(self, rid: UUID) -> Entry:
        f = self.factors
        initial = await f.approvals.get(rid, f.clock.now())
        if not initial:
            raise closed()
        state = await f.store.lock(initial.account_id)
        entry = await f.approvals.get(rid, f.clock.now())
        if not entry or entry.version != state.version or entry.request.expires_at <= f.clock.now():
            raise closed()
        return entry

    async def options(self, rid: UUID) -> Options:
        f = self.factors
        async with f.uow.transaction():
            entry = await self._current(rid)
            if entry.granted:
                raise closed()
            return await f.options("approve_device", rid)

    async def approve(self, rid: UUID, proof: Proof) -> None:
        f = self.factors
        async with f.uow.transaction():
            entry = await self._current(rid)
            if entry.granted:
                raise closed()
            await f.assertion(proof, "approve_device", rid, entry.account_id, trusted=True)
            sid = entry.request.session_id
            if sid:
                if not await f.approvals.lift(sid, entry.account_id, f.clock.now()):
                    raise closed()
                await f.approvals.discard(rid)
            else:
                await f.approvals.grant(rid)
            await f.security.record(
                entry.account_id, "approval_granted", f.clock.now(), sid, entry.device
            )

    async def reject(self, rid: UUID, session: Session) -> None:
        f = self.factors
        async with f.uow.transaction():
            entry = await self._current(rid)
            if entry.granted or session.account_id != entry.account_id:
                raise closed()
            await f.sessions._owned_sessions(session, ids={session.session_id}, lock=True)
            await f.approvals.discard(rid)
            await f.security.record(
                entry.account_id,
                "approval_rejected",
                f.clock.now(),
                entry.request.session_id,
                entry.device,
            )

    async def _check(self, rid: UUID, client: Client, secret: str) -> Entry:
        entry = await self._current(rid)
        if (
            entry.request.session_id
            or entry.request.client != client
            or not secrets.compare_digest(entry.digest, digest(secret))
        ):
            raise closed()
        return entry

    async def cancel(self, rid: UUID, client: Client, secret: str) -> None:
        f = self.factors
        async with f.uow.transaction():
            await self._check(rid, client, secret)
            await f.approvals.discard(rid)

    async def claim(self, rid: UUID, client: Client, secret: str) -> Pair:
        f = self.factors
        async with f.uow.transaction():
            entry = await self._check(rid, client, secret)
            if not entry.granted:
                raise AppError("approval_pending", 409)
            await f.approvals.discard(rid)
            return await f.sessions.issue(
                entry.account_id, client, device=entry.device, approved=True
            )
