import secrets
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from uuid import UUID

from simplechat.identity.application.ports.inbound.sessions import Pair
from simplechat.identity.application.ports.outbound import Passwords
from simplechat.identity.application.ports.outbound.approvals import Approvals
from simplechat.identity.application.ports.outbound.factors import (
    CodeStatus,
    FactorCryptoPort,
    FactorStore,
)
from simplechat.identity.application.use_cases import AccountService
from simplechat.identity.application.use_cases.security import SecurityService
from simplechat.identity.application.use_cases.sessions import SessionService
from simplechat.identity.domain import InvalidField, normalize_display_name, validate_password
from simplechat.identity.domain.approvals import Approval, Entry, Pending
from simplechat.identity.domain.factors import Challenge, Key, KeyInfo, Options, Proof, State
from simplechat.identity.domain.recovery import SETUP_LIFETIME, digest, phrase
from simplechat.identity.domain.sessions import Client, DeviceInfo, Session
from simplechat.shared.errors import AppError
from simplechat.shared.ports import Clock, Ids, UnitOfWork


@dataclass(frozen=True, slots=True)
class Status:
    password_enabled: bool
    totp_enabled: bool
    codes_ready: bool
    restricted_until: datetime | None
    keys: list[KeyInfo]


@dataclass(frozen=True, slots=True)
class Result:
    pair: Pair | None = None
    options: Options | None = None
    secret: str | None = field(default=None, repr=False)
    challenge_id: UUID | None = None


def key_name(value: str | None) -> str:
    try:
        return normalize_display_name(value or "")
    except InvalidField:
        raise AppError("invalid_name", 422) from None


@dataclass(slots=True)
class FactorService:
    uow: UnitOfWork
    store: FactorStore
    crypto: FactorCryptoPort
    codes: CodeStatus
    accounts: AccountService
    passwords: Passwords
    sessions: SessionService
    security: SecurityService
    clock: Clock
    ids: Ids
    approvals: Approvals

    async def status(self, session: Session) -> Status:
        async with self.uow.transaction():
            state = await self.store.lock(session.account_id)
            await self.sessions._owned_sessions(session, ids={session.session_id}, lock=True)
            keys = await self.store.keys(session.account_id)
            return Status(
                state.password_hash is not None,
                state.totp is not None,
                await self.codes.codes_ready(session.account_id),
                session.restricted_until if session.restricted(self.clock.now()) else None,
                [KeyInfo(k.id, k.name, k.trusted, k.created_at, k.last_used_at) for k in keys],
            )

    async def request(
        self, state: State, client: Client, device: DeviceInfo, secret: str, sid: UUID | None
    ) -> Approval:
        now = self.clock.now()
        approval = Approval(
            self.ids.new(),
            phrase(),
            now,
            now + timedelta(minutes=5),
            device.device_name,
            client,
            sid,
        )
        await self.approvals.put(
            Entry(approval, state.account_id, state.version, digest(secret), device)
        )
        await self.security.record(state.account_id, "approval_requested", now, sid, device)
        return approval

    async def _login(self, state: State, client: Client, device: DeviceInfo) -> Pair | Pending:
        if not state.approval:
            return await self.sessions.issue(state.account_id, client, device=device)
        secret = secrets.token_urlsafe(32)
        r = await self.request(state, client, device, secret, None)
        return Pending(r.request_id, secret, r.phrase, r.expires_at)

    async def password_login(
        self, login: str, password: str, code: str | None, client: Client, device: DeviceInfo
    ) -> Pair | Pending:
        credentials = await self.accounts.verify_password(login, password, device=device)
        async with self.uow.transaction():
            state = await self.store.lock(credentials.profile.account_id)
            if not state.password_hash or state.password_hash != credentials.password_hash:
                raise AppError("invalid_credentials", 401)
            if state.totp is None:
                return await self._login(state, client, device)
            if not code:
                raise AppError("totp_required", 401)
            try:
                state.accept_step(
                    self.crypto.step(state.account_id, state.totp, code, self.clock.now())
                )
            except AppError:
                await self.security.record(
                    state.account_id, "login_failed", self.clock.now(), None, device
                )
            else:
                await self.store.save(state)
                return await self._login(state, client, device)
        raise AppError("invalid_totp", 401)

    async def _issue(
        self,
        action: str,
        target: UUID | None,
        account_id: UUID | None,
        data: bytes,
        session: Session | None = None,
        version: int | None = None,
    ) -> UUID:
        challenge = Challenge(
            self.ids.new(),
            action,
            target,
            account_id,
            session.session_id if session else None,
            version,
            self.clock.now()
            + (
                SETUP_LIFETIME
                if action in {"recover_register", "recover_totp"}
                else timedelta(minutes=5)
            ),
            data,
        )
        await self.store.issue(challenge)
        return challenge.id

    async def _take(
        self,
        proof: Proof,
        action: str,
        target: UUID | None,
        account_id: UUID | None,
        session: Session | None = None,
        version: int | None = None,
    ) -> bytes:
        c = await self.store.take(proof.challenge_id) if proof.challenge_id else None
        if (
            not c
            or self.clock.now() >= c.expires_at
            or (c.action, c.target, c.account_id, c.session_id, c.version)
            != (action, target, account_id, session.session_id if session else None, version)
        ):
            raise AppError("invalid_challenge", 403)
        return c.data

    async def options(
        self,
        action: str,
        target: UUID | None,
        account_id: UUID | None = None,
        *,
        session: Session | None = None,
        version: int | None = None,
    ) -> Options:
        nonce = self.crypto.nonce()
        registration = action in {"recover_register", "key_finish", "device_finish"}
        keys = await self.store.keys(account_id) if account_id and session else []
        if not registration:
            keys = [
                k
                for k in keys
                if not k.trusted and not (action == "confirm:key_remove" and k.id == target)
            ]
        cid = await self._issue(action, target, account_id, nonce, session, version)
        return Options(
            cid,
            self.crypto.options(
                nonce, account_id if registration else None, action == "device_finish", keys
            ),
        )

    async def login_options(self) -> Options:
        async with self.uow.transaction():
            return await self.options("login", None)

    async def confirm_options(self, session: Session, action: str, target: UUID | None) -> Options:
        # Distinguish reauthentication from both enrollment and public login.
        async with self.uow.transaction():
            state = await self._active(session)
            return await self.options(
                "confirm:" + action,
                target,
                session.account_id,
                session=session,
                version=state.version,
            )

    async def assertion(
        self,
        proof: Proof,
        action: str,
        target: UUID | None,
        account_id: UUID,
        *,
        trusted: bool = False,
        session: Session | None = None,
        version: int | None = None,
    ) -> UUID:
        nonce = await self._take(
            proof, action, target, account_id if session else None, session, version
        )
        data = proof.credential or {}
        identifier = self.crypto.identifier(data)
        key = next(
            (
                k
                for k in await self.store.keys(account_id)
                if k.credential_id == identifier and k.trusted == trusted
            ),
            None,
        )
        if key is None:
            raise AppError("invalid_passkey", 403)
        counter = self.crypto.verify(nonce, data, key)
        await self.store.update(replace(key, counter=counter, last_used_at=self.clock.now()))
        return key.id

    async def key_login(self, proof: Proof, client: Client, device: DeviceInfo) -> Pair | Pending:
        async with self.uow.transaction():
            owner = await self.store.owner(self.crypto.identifier(proof.credential or {}))
            if owner is None:
                raise AppError("invalid_passkey", 403)
            state = await self.store.lock(owner)
            await self.assertion(proof, "login", None, owner)
            return await self._login(state, client, device)

    async def register_key(
        self,
        state: State,
        proof: Proof,
        action: str,
        target: UUID | None,
        name: str,
        *,
        session: Session | None = None,
    ) -> None:
        trusted = action == "device_finish"
        nonce = await self._take(
            proof, action, target, state.account_id, session, state.version if session else None
        )
        identifier, public_key, counter = self.crypto.register(
            nonce, proof.credential or {}, trusted
        )
        await self.store.put(
            Key(
                self.ids.new(),
                key_name(name),
                trusted,
                self.clock.now(),
                None,
                state.account_id,
                identifier,
                public_key,
                counter,
            )
        )

    async def _active(self, session: Session) -> State:
        state = await self.store.lock(session.account_id)
        current, _, now = await self.sessions._owned_sessions(session, lock=True)
        if current.restricted(now):
            raise AppError("session_restricted", 403)
        return state

    async def authorize(
        self, session: Session, action: str, target: UUID | None, proof: Proof
    ) -> State:
        state = await self._active(session)
        if proof.credential is not None:
            key_id = await self.assertion(
                proof,
                "confirm:" + action,
                target,
                state.account_id,
                session=session,
                version=state.version,
            )
            if action == "key_remove" and key_id == target:
                raise AppError("different_key_required", 403)
        else:
            if (
                action in {"password_disable", "password_enable"}
                or not state.password_hash
                or not proof.password
                or len(proof.password) > 128
                or not await self.passwords.verify(proof.password, state.password_hash)
            ):
                raise AppError("invalid_credentials", 403)
            if state.totp:
                state.accept_step(
                    self.crypto.step(
                        session.account_id, state.totp, proof.totp or "", self.clock.now()
                    )
                )
                await self.store.save(state)
        return state

    async def change(
        self,
        session: Session,
        action: str,
        target: UUID | None,
        proof: Proof,
        name: str | None,
        new_password: str | None,
        code: str | None,
    ) -> Result:
        async with self.uow.transaction():
            if action in {"totp_finish", "key_finish", "device_finish"}:
                state = await self._active(session)
            else:
                state = await self.authorize(session, action, target, proof)
            uid = state.account_id
            renew = False
            event = "factors_changed"
            if action in {"key_start", "device_start"}:
                options = await self.options(
                    action.replace("_start", "_finish"),
                    None,
                    uid,
                    session=session,
                    version=state.version,
                )
                return Result(options=options)
            if action in {"key_finish", "device_finish"}:
                await self.register_key(state, proof, action, None, name or "", session=session)
            elif action in {"approval_enable", "approval_disable"}:
                if action == "approval_enable":
                    if not any(k.trusted for k in await self.store.keys(uid)):
                        raise AppError("device_required", 409)
                    if not await self.codes.codes_ready(uid):
                        raise AppError("codes_required", 409)
                state.approval = action == "approval_enable"
                event = "approval_changed"
            elif action == "emergency":
                if target is None:
                    raise AppError("operation_required", 422)
                if not await self.approvals.protect(uid, target, self.clock.now()):
                    return Result()
                await self.codes.invalidate(uid)
                renew = True
                event = "emergency"
            elif action in {"key_remove", "key_rename"}:
                keys = await self.store.keys(uid)
                key = next((k for k in keys if k.id == target), None)
                if key is None:
                    raise AppError("key_not_found", 404)
                if action == "key_remove":
                    state.check_removal(key, keys)
                    await self.store.remove(key)
                    renew = True
                else:
                    await self.store.update(replace(key, name=key_name(name)))
            elif action in {"totp_start", "totp_finish", "totp_remove"}:
                if not state.password_hash:
                    raise AppError("password_disabled", 409)
                if action == "totp_start":
                    secret, data = self.crypto.new_totp(uid)
                    cid = await self._issue("totp_finish", None, uid, data, session, state.version)
                    return Result(secret=secret, challenge_id=cid)
                renew = state.totp is not None
                if action == "totp_finish":
                    data = await self._take(proof, action, None, uid, session, state.version)
                    state.last_step = self.crypto.step(
                        uid, data, proof.totp or "", self.clock.now()
                    )
                    state.totp = data
                else:
                    state.last_step = state.totp = None
            elif action in {"password_disable", "password_enable", "password_change"}:
                await self._password(state, action, new_password, code)
                renew = True
            else:
                raise AppError("invalid_action", 422)
            state.version += 1
            await self.store.save(state)
            pair = await self.sessions.renew(session) if renew else None
            await self.security.record(
                uid, event, self.clock.now(), session.session_id, session.device
            )
            return Result(pair=pair)

    async def _password(
        self, state: State, action: str, password: str | None, code: str | None
    ) -> None:
        if (action == "password_enable") != (state.password_hash is None):
            raise AppError("invalid_mode", 409)
        if action == "password_disable":
            if not await self.codes.codes_ready(state.account_id):
                raise AppError("codes_required", 409)
            state.password_hash = None
            return
        if action == "password_enable" and state.totp:
            state.accept_step(
                self.crypto.step(state.account_id, state.totp, code or "", self.clock.now())
            )
        try:
            validate_password(password or "")
        except InvalidField:
            raise AppError("invalid_password", 422) from None
        state.password_hash = await self.passwords.hash(password or "")
