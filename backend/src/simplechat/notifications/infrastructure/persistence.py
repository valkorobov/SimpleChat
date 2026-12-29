"""Each registration has its own identity so reassignment cannot transfer queued alerts."""

import hashlib
import os
from datetime import datetime
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    delete,
    func,
    or_,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, load_only, mapped_column

from simplechat.notifications.application.delivery import Channel, Client, PushAccess
from simplechat.notifications.application.use_cases import (
    PreviewSettings,
    Principal,
    WebBinding,
    WebMode,
    WebSettings,
)
from simplechat.notifications.application.web import DEFAULT_EVENTS, WebEvents, WebSubscription
from simplechat.shared.database import Base, DeferredOperation
from simplechat.shared.errors import AppError


class PushDevice(Base):
    __tablename__ = "push_devices"
    __table_args__ = (
        CheckConstraint(
            "(preview_version IS NULL AND preview_public_key IS NULL) OR "
            "(preview_version IS NOT NULL AND preview_version = 1 AND "
            "(preview_public_key IS NULL OR octet_length(preview_public_key) = 65))",
            name="preview",
        ),
        CheckConstraint(
            "(channel='apns' AND web_mode IS NULL AND web_key_id IS NULL) OR "
            "(channel='web' AND preview_version IS NULL AND preview_public_key IS NULL "
            "AND web_mode IS NOT NULL AND web_mode IN ('hidden','full') "
            "AND web_key_id IS NOT NULL AND web_key_id ~ '^[A-Za-z0-9_-]{1,64}$')",
            name="channel",
        ),
        CheckConstraint(
            "channel='web' OR num_nonnulls(web_message_since, web_membership_since, "
            "web_security_since, web_call_since) = 0",
            name="web_events",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    account_id: Mapped[UUID] = mapped_column(index=True)
    session_id: Mapped[UUID] = mapped_column(unique=True)
    digest: Mapped[bytes] = mapped_column(unique=True)
    ciphertext: Mapped[bytes]
    preview_version: Mapped[int | None]
    preview_public_key: Mapped[bytes | None]
    channel: Mapped[Channel] = mapped_column(String, server_default="apns")
    web_mode: Mapped[WebMode | None] = mapped_column(String)
    web_key_id: Mapped[str | None]
    web_message_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    web_membership_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    web_security_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    web_call_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )
    bound_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )


class CallActivity(Base):
    __tablename__ = "call_activities"
    id: Mapped[UUID] = mapped_column(primary_key=True)
    account_id: Mapped[UUID]
    session_id: Mapped[UUID] = mapped_column(index=True)
    room_id: Mapped[UUID]
    endpoint_id: Mapped[UUID]
    seat_id: Mapped[UUID] = mapped_column(unique=True)
    version: Mapped[int] = mapped_column(BigInteger)
    digest: Mapped[bytes] = mapped_column(unique=True)
    ciphertext: Mapped[bytes]
    approved_version: Mapped[int | None] = mapped_column(BigInteger)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class WebPushState(Base):
    __tablename__ = "web_push_state"
    session_id: Mapped[UUID] = mapped_column(primary_key=True)
    revision: Mapped[str]


def decrypt_subscription(key: AESGCM, device_id: UUID, ciphertext: bytes) -> WebSubscription:
    data = key.decrypt(ciphertext[:12], ciphertext[12:], b"web:" + device_id.bytes)
    return WebSubscription.decode(data)


def _web_events(device: PushDevice) -> WebEvents:
    if not any(
        (
            device.web_message_since,
            device.web_membership_since,
            device.web_security_since,
            device.web_call_since,
        )
    ):
        return DEFAULT_EVENTS
    return WebEvents(
        message=device.web_message_since is not None,
        membership=device.web_membership_since is not None,
        security=device.web_security_since is not None,
        incoming_call=device.web_call_since is not None,
    )


def _web_binding(device: PushDevice) -> WebBinding:
    assert device.web_key_id is not None and device.web_mode is not None
    return WebBinding(str(device.id), device.web_key_id, device.web_mode, _web_events(device))


class VoIPDevice(Base):
    __tablename__ = "voip_devices"
    __table_args__ = (CheckConstraint("(digest IS NULL) = (ciphertext IS NULL)", name="token"),)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    account_id: Mapped[UUID] = mapped_column(index=True)
    session_id: Mapped[UUID] = mapped_column(unique=True)
    secret_digest: Mapped[bytes]
    digest: Mapped[bytes | None] = mapped_column(unique=True)
    ciphertext: Mapped[bytes | None]
    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )
    last_ring: Mapped[bytes | None]


def voip_digest(session_id: UUID, secret: bytes) -> bytes:
    return hashlib.sha256(b"voip-secret:" + session_id.bytes + secret).digest()


class PushJob(DeferredOperation, Base):
    __tablename__ = "push_jobs"
    __table_args__ = (
        UniqueConstraint("device_id", "message_id"),
        UniqueConstraint("device_id", "event_id"),
        UniqueConstraint("device_id", "membership_id", "membership_seq"),
        CheckConstraint(
            "num_nonnulls(message_id, membership_seq, event_id) = 1 "
            "AND (membership_id IS NULL) = (event_id IS NOT NULL) "
            "AND (membership_seq IS NULL OR membership_seq > 0)",
            name="target",
        ),
        Index("ix_push_jobs_ready", "available_at", postgresql_where=text("failed_at IS NULL")),
        Index(None, "created_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))
    device_id: Mapped[UUID] = mapped_column(ForeignKey("push_devices.id", ondelete="CASCADE"))
    message_id: Mapped[UUID | None]
    membership_id: Mapped[UUID | None]
    membership_seq: Mapped[int | None] = mapped_column(BigInteger)
    event_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    lease: Mapped[UUID | None]
    attempts: Mapped[int] = mapped_column(server_default="0")
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None]


async def lock_registration(session: AsyncSession, session_id: UUID) -> None:
    # Serializes in-flight registrations with async session.revoked, even when
    # the registration row doesn't exist yet. Separate namespace from token locks.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(1622, hashtext(:sid))"), {"sid": str(session_id)}
    )


async def schedule(
    session: AsyncSession,
    account_id: UUID,
    created_at: datetime,
    *,
    message_id: UUID | None = None,
    membership_id: UUID | None = None,
    membership_seq: int | None = None,
    event_id: int | None = None,
    allow_web: bool = False,
) -> set[Channel]:
    # No new installations or reassigned tokens may inherit earlier alerts.
    # The caller inserts the inbox marker in this same transaction.
    channels = await session.scalars(
        text("""
            INSERT INTO push_jobs(
                device_id, message_id, membership_id, membership_seq, event_id, created_at
            )
            SELECT d.id, :message, :membership, :seq, :event, :created
            FROM push_devices d
            WHERE d.account_id=:account AND d.bound_at<=:created
              AND ((d.channel='apns' AND (CAST(:seq AS bigint) IS NULL OR d.preview_version=1))
                   OR (d.channel='web' AND :allow_web AND (
                       num_nonnulls(d.web_message_since, d.web_membership_since,
                                    d.web_security_since, d.web_call_since)=0
                       OR CASE WHEN CAST(:message AS uuid) IS NOT NULL THEN d.web_message_since
                               WHEN CAST(:seq AS bigint) IS NOT NULL THEN d.web_membership_since
                               ELSE d.web_security_since END <= :created
                   )))
              AND :created > now()-interval '24 hours'
            ORDER BY d.id FOR KEY SHARE OF d
            ON CONFLICT DO NOTHING
            RETURNING (SELECT channel FROM push_devices WHERE id=push_jobs.device_id)
        """),
        dict(
            account=account_id,
            created=created_at,
            message=message_id,
            membership=membership_id,
            seq=membership_seq,
            event=event_id,
            allow_web=allow_web,
        ),
    )
    return set(channels)


class SqlPushStore:
    def __init__(self, session: AsyncSession, key: AESGCM, access: PushAccess) -> None:
        self.session = session
        self.key = key
        self.access = access

    async def _authorize(self, principal: Principal, *, client: Client = "ios") -> None:
        await lock_registration(self.session, principal.session_id)
        if not await self.access.allowed(
            principal.account_id,
            principal.session_id,
            generation=principal.generation,
            client=client,
        ):
            raise AppError("unauthorized", 401)

    async def web_binding(self, principal: Principal) -> tuple[str, WebBinding | None]:
        # Return one consistent view without loading the encrypted credentials.
        statement = (
            select(WebPushState.revision, PushDevice)
            .options(
                load_only(
                    PushDevice.id,
                    PushDevice.web_key_id,
                    PushDevice.web_mode,
                    PushDevice.web_message_since,
                    PushDevice.web_membership_since,
                    PushDevice.web_security_since,
                    PushDevice.web_call_since,
                )
            )
            .outerjoin(
                PushDevice,
                (PushDevice.session_id == WebPushState.session_id)
                & (PushDevice.account_id == principal.account_id)
                & (PushDevice.channel == "web"),
            )
            .where(WebPushState.session_id == principal.session_id)
        )
        row = (await self.session.execute(statement)).one_or_none()
        if row is None:
            return "initial", None
        revision, device = row._tuple()
        return revision, _web_binding(device) if device else None

    def _same_subscription(self, device: PushDevice, settings: WebSettings) -> bool:
        if device.web_key_id != settings.key_id:
            return False
        try:
            return (
                decrypt_subscription(self.key, device.id, device.ciphertext)
                == settings.subscription
            )
        except (InvalidTag, ValueError):
            # A fresh registration can replace an unreadable address, never inherit its jobs.
            return False

    async def _set_events(self, device: PushDevice, events: WebEvents) -> None:
        if not (events.message or events.membership or events.security or events.incoming_call):
            raise AppError("invalid_request", 422)

        # Use the same database clock as bound_at. A legacy registration has
        # three implicit opt-ins from its original binding time.
        now = await self.session.scalar(select(func.clock_timestamp()))
        before = _web_events(device)

        def since(enabled: bool, old: bool, started: datetime | None) -> datetime | None:
            if not enabled:
                return None
            return (started or device.bound_at) if old and device.bound_at else now

        device.web_message_since = since(events.message, before.message, device.web_message_since)
        device.web_membership_since = since(
            events.membership, before.membership, device.web_membership_since
        )
        device.web_security_since = since(
            events.security, before.security, device.web_security_since
        )
        device.web_call_since = since(
            events.incoming_call, before.incoming_call, device.web_call_since
        )
        disabled = [
            column.is_not(None)
            for enabled, column in (
                (events.message, PushJob.message_id),
                (events.membership, PushJob.membership_seq),
                (events.security, PushJob.event_id),
            )
            if not enabled
        ]
        if disabled and device.bound_at:
            await self.session.execute(
                delete(PushJob).where(PushJob.device_id == device.id, or_(*disabled))
            )

    async def bind_web(
        self,
        principal: Principal,
        revision: str,
        settings: WebSettings | None,
        active_key: str,
        *,
        allow_calls: bool = False,
    ) -> tuple[str, WebBinding | None]:
        db = self.session
        owner = principal.session_id
        selector = PushDevice.session_id == owner
        if settings is not None:
            digest = settings.subscription.digest()
            await db.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": int.from_bytes(digest[:8], signed=True)},
            )
            selector = selector | (PushDevice.digest == digest)
        await self._authorize(principal, client="web")
        state = await db.get(WebPushState, owner)
        previous = state.revision if state is not None else "initial"
        rows = await db.scalars(
            select(PushDevice)
            .where(PushDevice.channel == "web", selector)
            .order_by(PushDevice.id)
            .with_for_update()
        )
        devices = list(rows)
        current = next((d for d in devices if d.session_id == owner), None)
        if revision != previous:
            if settings is None and current is None:
                # A lost DELETE response can be retried without advancing the revision twice.
                return previous, None
            raise AppError("binding_conflict", 409)

        if settings is not None:
            # A paused pilot forbids new call opt-ins. It must not block
            # ordinary alerts if the current session renews its subscription.
            if (
                settings.events is not None
                and settings.events.incoming_call
                and not allow_calls
                and (current is None or current.web_call_since is None)
            ):
                raise AppError("incoming_call_unavailable", 409)
            if current is not None and self._same_subscription(current, settings):
                change = settings.events is not None and _web_events(current) != settings.events
                if current.web_mode == settings.mode and not change:
                    return previous, _web_binding(current)
                if change and settings.events is not None:
                    await self._set_events(current, settings.events)
                current.web_mode = settings.mode
                current.registered_at = func.clock_timestamp()
            else:
                if active_key != settings.key_id:
                    raise AppError("vapid_key_changed", 409)
                for device in devices:
                    if device.session_id != owner and await self.access.allowed(
                        device.account_id, device.session_id, client="web"
                    ):
                        raise AppError("binding_conflict", 409)
                    await db.delete(device)
                await db.flush()
                identifier, nonce = uuid4(), os.urandom(12)
                current = PushDevice(
                    id=identifier,
                    account_id=principal.account_id,
                    session_id=owner,
                    channel="web",
                    digest=settings.subscription.digest(),
                    ciphertext=nonce
                    + self.key.encrypt(
                        nonce, settings.subscription.encode(), b"web:" + identifier.bytes
                    ),
                    web_mode=settings.mode,
                    web_key_id=settings.key_id,
                )
                if settings.events is not None:
                    await self._set_events(current, settings.events)
                db.add(current)
        elif current is not None:
            await db.delete(current)
            current = None

        # A DELETE without an existing binding still fences an earlier concurrent first PUT.
        if state is None:
            state = WebPushState(session_id=owner)
            db.add(state)
        state.revision = str(uuid4())
        return state.revision, _web_binding(current) if current else None

    async def bind_voip(
        self,
        principal: Principal,
        token: bytes | None,
        device_secret: bytes | None,
        *,
        token_pending: bool,
    ) -> None:
        db = self.session
        owner = principal.session_id
        selector = VoIPDevice.session_id == owner
        digest = None
        if token is not None:
            digest = hashlib.sha256(b"voip-token:" + token).digest()
            await db.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": int.from_bytes(digest[:8], signed=True)},
            )
            selector = selector | (VoIPDevice.digest == digest)
        await self._authorize(principal)
        rows = await db.scalars(
            select(VoIPDevice).where(selector).order_by(VoIPDevice.id).with_for_update()
        )
        current = None
        for device in rows:
            if device.session_id == owner and device_secret is not None:
                current = device
            else:
                # Do not let a token keep receiving calls for its previous account.
                await db.delete(device)
        if device_secret is None:
            return
        secret_digest = voip_digest(owner, device_secret)
        if token_pending and current is not None and current.secret_digest == secret_digest:
            # Cold launch can precede PushKit's first callback. Preserve the
            # previous token and its timestamp until iOS reports a change.
            return
        await db.flush()
        if current is None:
            current = VoIPDevice(id=uuid4(), account_id=principal.account_id, session_id=owner)
            db.add(current)
        else:
            # A late 410 for an earlier registration must not clear a current token.
            current.registered_at = func.clock_timestamp()
        current.secret_digest = secret_digest
        current.digest = digest
        if token is None:
            current.ciphertext = None
        else:
            nonce = os.urandom(12)
            current.ciphertext = nonce + self.key.encrypt(nonce, token, b"voip:" + current.id.bytes)

    async def bind(
        self, principal: Principal, token: bytes | None, preview: PreviewSettings | None = None
    ) -> None:
        # Serialize sessions registering the same token even when no device row exists.
        db = self.session
        digest = hashlib.sha256(token).digest() if token is not None else None
        if digest:
            await db.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": int.from_bytes(digest[:8], signed=True)},
            )
        await self._authorize(principal)
        owner = principal.session_id
        version = preview.version if preview else None
        public_key = preview.public_key if preview else None
        existing = await db.scalars(
            select(PushDevice)
            .where(
                PushDevice.channel == "apns",
                (PushDevice.session_id == owner) | (PushDevice.digest == digest),
            )
            .order_by(PushDevice.id)
            .with_for_update()
        )
        for device in existing:
            if device.session_id == owner and device.digest == digest:
                # A retry from the same installation must not lose pending notifications.
                await db.execute(
                    text("""
                        UPDATE push_devices SET registered_at = clock_timestamp(),
                            preview_version = :version, preview_public_key = :public_key
                        WHERE id=:id
                    """),
                    {"id": device.id, "version": version, "public_key": public_key},
                )
                return
            await db.delete(device)
        if token is not None:
            await db.flush()
            device_id, nonce = uuid4(), os.urandom(12)
            ciphertext = nonce + self.key.encrypt(nonce, token, device_id.bytes)
            db.add(
                PushDevice(
                    id=device_id,
                    account_id=principal.account_id,
                    session_id=owner,
                    digest=digest,
                    ciphertext=ciphertext,
                    preview_version=version,
                    preview_public_key=public_key,
                )
            )
