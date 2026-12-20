import secrets
from dataclasses import dataclass
from uuid import UUID

from simplechat.identity.application.ports.outbound.recovery import RecoveryStore
from simplechat.identity.application.use_cases.factors import FactorService
from simplechat.identity.domain import InvalidField, normalize_login, validate_password
from simplechat.identity.domain.factors import Options, Proof, State
from simplechat.identity.domain.recovery import (
    REQUEST_LIFETIME,
    SETUP_LIFETIME,
    Issued,
    Method,
    Overview,
    Progress,
    Purpose,
    Recovery,
    Setup,
    Started,
    code_digest,
    digest,
    generate_codes,
    phrase,
)
from simplechat.identity.domain.sessions import DeviceInfo, Session
from simplechat.shared.errors import AppError


def invalid() -> AppError:
    return AppError("invalid_recovery")


@dataclass
class RecoveryService:
    factors: FactorService
    store: RecoveryStore

    async def _record(self, owner: UUID, kind: str, session: Session | None = None) -> None:
        await self.factors.security.record(
            owner,
            kind,
            self.factors.clock.now(),
            session.session_id if session else None,
            session.device if session else DeviceInfo("SimpleChat", None, None, None),
        )

    async def _changed(self, state: State, kind: str) -> None:
        state.version += 1
        await self.factors.store.save(state)
        await self.store.invalidate(state.account_id)
        await self._record(state.account_id, kind)

    async def overview(self, session: Session) -> Overview:
        async with self.factors.uow.transaction(snapshot=True):
            return await self.store.overview(session.account_id, self.factors.clock.now())

    async def issue(self, session: Session, proof: Proof) -> Issued:
        f = self.factors
        async with f.uow.transaction():
            state = await f.authorize(session, "recovery_codes", None, proof)
            batch = f.ids.new()
            codes = generate_codes()
            await self.store.stage(
                state.account_id,
                batch,
                session.session_id,
                state.version,
                [code_digest(c) for c in codes],
                f.clock.now(),
            )
            return Issued(batch, codes)

    async def confirm(self, session: Session, batch: UUID) -> None:
        f = self.factors
        async with f.uow.transaction():
            state = await f.store.lock(session.account_id)
            current, _, now = await f.sessions._owned_sessions(
                session, ids={session.session_id}, lock=True
            )
            if current.restricted(now):
                raise AppError("session_restricted", 403)
            hashes = await self.store.staged(
                state.account_id, batch, current.session_id, state.version, now
            )
            await self.store.activate(state.account_id, batch, hashes, now)
            await self._changed(state, "recovery_changed")

    async def _reauth(
        self, owner: UUID, session: Session, proof: Proof, action: str, target: UUID
    ) -> State:
        # A vote or acceptance affects two accounts. Lock in UUID order, before
        # locking any session or request, even for reciprocal trusted contacts.
        if owner == session.account_id:
            return await self.factors.authorize(session, action, target, proof)
        if session.account_id < owner:
            await self.factors.store.lock(session.account_id)
        state = await self.factors.store.lock(owner)
        await self.factors.authorize(session, action, target, proof)
        return state

    async def contact(self, session: Session, target: UUID, action: str, proof: Proof) -> None:
        if target == session.account_id:
            raise AppError("invalid_contact", 422)
        owner, other = (
            (session.account_id, target)
            if action in ("invite", "remove")
            else (target, session.account_id)
        )
        async with self.factors.uow.transaction():
            state = await self._reauth(owner, session, proof, "recovery_contact", target)
            await self.store.change(owner, other, action)
            await self._changed(state, "recovery_changed")
            await self._record(
                other, "recovery_invite" if action == "invite" else "recovery_changed"
            )

    async def start(
        self, login: str, method: Method, purpose: Purpose, public_key: bytes
    ) -> Started:
        f = self.factors
        now = f.clock.now()
        result = Started(f.ids.new(), phrase(), now + REQUEST_LIFETIME)
        # A duplicate social request and an unknown or unconfigured account all
        # receive a fresh, independent opaque response; never return a prior grant.
        try:
            login = normalize_login(login)
        except InvalidField:
            return result
        async with f.uow.transaction():
            owner = await f.store.by_login(login)
            if owner is None:
                return result
            state = await f.store.lock(owner)
            if purpose == "totp" and (
                not state.totp or not any(not k.trusted for k in await f.store.keys(owner))
            ):
                return result
            if method == "device" and not any(k.trusted for k in await f.store.keys(owner)):
                return result
            contacts = []
            if method == "contacts":
                contacts = [c.account_id for c in await self.store.contacts(owner) if c.accepted]
                if len(contacts) != 3 or await self.store.busy(owner, state.version, now):
                    return result
            req = Recovery(
                result.request_id,
                owner,
                state.version,
                purpose,
                method,
                result.phrase,
                public_key,
                now,
                result.expires_at,
                contacts,
            )
            await self.store.save(req)
            if method != "code":
                await self._record(owner, "recovery_started")
                for uid in contacts:
                    await self._record(uid, "recovery_invite")
            return result

    async def _current(self, rid: UUID, state: State) -> Recovery:
        r = await self.store.get(rid, lock=True)
        if (
            not r
            or r.account_id != state.account_id
            or not r.active(self.factors.clock.now(), state.version)
        ):
            raise invalid()
        if r.method == "contacts":
            current = {c.account_id for c in await self.store.contacts(r.account_id) if c.accepted}
            if current != set(r.contacts) or len(current) != 3:
                raise invalid()
        return r

    async def vote(self, session: Session, rid: UUID, approve: bool, proof: Proof) -> None:
        async with self.factors.uow.transaction():
            r = await self.store.get(rid)
            if not r or session.account_id not in r.contacts:
                raise invalid()
            state = await self._reauth(r.account_id, session, proof, "recovery_vote", rid)
            r = await self._current(rid, state)
            old = r.ready_at
            now = self.factors.clock.now()
            r.vote(session.account_id, approve, now)
            if r.expires_at <= now:
                await self._cancel(r)
                return
            await self.store.save(r)
            if old != r.ready_at:
                await self._record(
                    r.account_id, "recovery_waiting" if r.ready_at else "recovery_changed"
                )

    async def _cancel(self, r: Recovery) -> None:
        await self.store.discard(r.request_id)
        await self._record(r.account_id, "recovery_cancelled")

    async def owner_cancel(self, session: Session, rid: UUID) -> None:
        async with self.factors.uow.transaction():
            state = await self.factors.store.lock(session.account_id)
            await self.factors.sessions._owned_sessions(
                session, ids={session.session_id}, lock=True
            )
            await self._cancel(await self._current(rid, state))

    async def device_options(self, rid: UUID) -> Options:
        async with self.factors.uow.transaction():
            return await self.factors.options("recover_device", rid)

    async def device(self, rid: UUID, proof: Proof) -> None:
        f = self.factors
        async with f.uow.transaction():
            existing = await self.store.get(rid)
            if not existing or existing.method != "device":
                raise invalid()
            state = await f.store.lock(existing.account_id)
            r = await self._current(rid, state)
            if r.ready_at:
                raise invalid()
            try:
                await f.assertion(proof, "recover_device", rid, r.account_id, trusted=True)
            except AppError:
                raise invalid() from None
            r.ready_at = f.clock.now()
            await self.store.save(r)
            await self._record(r.account_id, "recovery_waiting")

    async def _signed(
        self, rid: UUID, action: str, payload: str, signature: bytes
    ) -> tuple[Recovery, State]:
        existing = await self.store.get(rid)
        message = f"simplechat-recovery-v1\n{rid}\n{action}\n{payload}".encode()
        if not existing or not self.store.verify(existing.public_key, message, signature):
            raise invalid()
        state = await self.factors.store.lock(existing.account_id)
        return await self._current(rid, state), state

    async def status(self, rid: UUID, payload: str, signature: bytes) -> Progress:
        async with self.factors.uow.transaction():
            try:
                r, _ = await self._signed(rid, "status", payload, signature)
            except AppError:
                return Progress(False, None)
            return Progress(r.approved(self.factors.clock.now()), r.ready_at)

    async def cancel(self, rid: UUID, payload: str, signature: bytes) -> None:
        async with self.factors.uow.transaction():
            try:
                r, _ = await self._signed(rid, "cancel", payload, signature)
            except AppError:
                return
            await self._cancel(r)

    async def claim(self, rid: UUID, payload: str, signature: bytes, code: str | None) -> Setup:
        f = self.factors
        async with f.uow.transaction():
            r, state = await self._signed(rid, "claim", payload, signature)
            now = f.clock.now()
            if r.session_hash:
                raise invalid()
            if r.method == "code":
                if not code or not await self.store.consume(r.account_id, code_digest(code)):
                    raise invalid()
                r.ready_at = now
                await self._record(r.account_id, "recovery_started")
            if not r.approved(now):
                raise invalid()
            secret = None
            if state.totp:
                secret, r.totp = f.crypto.new_totp(r.account_id)
            options = None
            if r.purpose == "totp":
                options = await f.options("recover_totp", rid)
            elif state.password_hash is None:
                options = await f.options("recover_register", rid, r.account_id)
            token = secrets.token_urlsafe(32)
            codes = generate_codes()
            r.hashes = [code_digest(c) for c in codes]
            r.session_hash = digest(token)
            r.session_until = min(r.expires_at, now + SETUP_LIFETIME)
            await self.store.save(r)
            return Setup(
                token,
                r.session_until,
                codes,
                secret,
                r.purpose == "full" and state.password_hash is not None,
                options is not None,
                options.challenge_id if options else None,
                options.options if options else None,
            )

    async def finish(
        self, rid: UUID, payload: str, signature: bytes, token: str, saved: bool, proof: Proof
    ) -> None:
        f = self.factors
        async with f.uow.transaction():
            r, state = await self._signed(rid, "finish", payload, signature)
            now = f.clock.now()
            owner = state.account_id
            if (
                not r.session_hash
                or not secrets.compare_digest(r.session_hash, digest(token))
                or not r.approved(now)
            ):
                raise invalid()
            if not saved:
                raise AppError("codes_unconfirmed", 422)
            if state.totp:
                if not r.totp:
                    raise invalid()
                state.last_step = f.crypto.step(owner, r.totp, proof.totp or "", now)
                state.totp = r.totp
            if r.purpose == "totp":
                if proof.password or not r.totp:
                    raise invalid()
                await f.assertion(proof, "recover_totp", rid, owner)
            else:
                state.approval = False
                if state.password_hash is None:
                    if proof.password:
                        raise invalid()
                    # Preserve the credential-ID uniqueness check during enrollment.
                    # A different ID for the same old key is not a replacement either.
                    previous = await f.store.keys(owner)
                    await f.register_key(state, proof, "recover_register", rid, "SimpleChat")
                    old_ids = {k.id for k in previous}
                    new_keys = [k for k in await f.store.keys(owner) if k.id not in old_ids]
                    if len(new_keys) != 1 or any(
                        k.public_key == new_keys[0].public_key for k in previous
                    ):
                        raise AppError("key_registered", 409)
                    for key in previous:
                        await f.store.remove(key)
                else:
                    await f.store.clear_keys(owner)
                    password = proof.password or ""
                    try:
                        validate_password(password)
                    except InvalidField as e:
                        raise AppError(str(e), 422) from None
                    if await f.passwords.verify(password, state.password_hash):
                        raise AppError("invalid_password", 422)
                    state.password_hash = await f.passwords.hash(password)
            if not r.active(f.clock.now(), state.version):
                raise invalid()
            await self.store.activate(owner, rid, r.hashes, now)
            await f.sessions.invalidate(owner)
            await self._changed(state, "recovery_completed")
