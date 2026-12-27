"""Short-lived call invitations never enter the durable alert queue."""

import asyncio
import hashlib
import logging
from datetime import UTC, datetime
from hmac import compare_digest
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select, update

from simplechat.notifications.application.delivery import PushAccess
from simplechat.notifications.infrastructure.apns import APNs
from simplechat.notifications.infrastructure.persistence import VoIPDevice, voip_digest
from simplechat.notifications.infrastructure.worker import Database
from simplechat.shared.errors import AppError

logger = logging.getLogger(__name__)


async def verify(database: Database, access: PushAccess, session_id: UUID, secret: bytes) -> UUID:
    """Prove the installation, never an entitlement to a particular call or chat."""
    digest = voip_digest(session_id, secret)
    async with database() as db:
        row = (
            await db.execute(
                select(VoIPDevice.id, VoIPDevice.account_id, VoIPDevice.secret_digest).where(
                    VoIPDevice.session_id == session_id
                )
            )
        ).one_or_none()
    if row is None:
        raise AppError("forbidden", 403)
    device_id, owner, registered = row._tuple()
    if not compare_digest(registered, digest):
        raise AppError("forbidden", 403)
    # Dormant devices can have an expired access token. Recheck the underlying
    # session even if notifications hasn't consumed the revocation event yet.
    if not await access.allowed(owner, session_id):
        raise AppError("forbidden", 403)
    async with database() as db:
        if (
            await db.scalar(
                select(VoIPDevice.id).where(
                    VoIPDevice.id == device_id, VoIPDevice.secret_digest == digest
                )
            )
            is None
        ):
            raise AppError("forbidden", 403)
    return owner


async def ring(
    database: Database,
    access: PushAccess,
    apns: APNs,
    key: AESGCM,
    account_id: UUID,
    call_id: UUID,
    expires_at: datetime,
    exclude_sessions: list[UUID],
    *,
    video: bool = False,
) -> None:
    # Realtime checks the live invitation and Chat permissions before this RPC.
    # Confirm the target registration and session just before each actual send.
    async def send(device_id: UUID, session_id: UUID) -> None:
        if not await access.allowed(account_id, session_id):
            return
        marker = hashlib.sha256(device_id.bytes + call_id.bytes).digest()
        async with database.begin() as db:
            row = (
                await db.execute(
                    update(VoIPDevice)
                    .where(
                        VoIPDevice.id == device_id,
                        VoIPDevice.account_id == account_id,
                        VoIPDevice.session_id == session_id,
                        VoIPDevice.ciphertext.is_not(None),
                        VoIPDevice.last_ring.is_distinct_from(marker),
                    )
                    .values(last_ring=marker)
                    .returning(VoIPDevice.ciphertext, VoIPDevice.registered_at)
                )
            ).one_or_none()
        if row is None or datetime.now(UTC) >= expires_at:
            return
        encrypted = row.ciphertext
        token = key.decrypt(encrypted[:12], encrypted[12:], b"voip:" + device_id.bytes)
        outcome = await apns.send_voip(
            uuid4(), token.hex(), call_id, expires_at.astimezone(UTC).isoformat(), video
        )
        if outcome.invalid:
            # Keep the foreground credential and any concurrently refreshed token.
            async with database.begin() as db:
                await db.execute(
                    update(VoIPDevice)
                    .where(
                        VoIPDevice.id == device_id,
                        VoIPDevice.registered_at == row.registered_at,
                    )
                    .values(ciphertext=None, digest=None)
                )
        if outcome.error:
            logger.warning("VoIP invitation delivery failed: %s", outcome.error)

    async def attempt(device_id: UUID, session_id: UUID) -> None:
        try:
            async with asyncio.timeout(3):
                await send(device_id, session_id)
        except (AppError, InvalidTag, TimeoutError, ValueError):
            # A single failed device must not interrupt delivery to its siblings.
            logger.warning("VoIP invitation unavailable for one device")

    cursor: UUID | None = None
    while datetime.now(UTC) < expires_at:
        query = (
            select(VoIPDevice.id, VoIPDevice.session_id)
            .where(
                VoIPDevice.account_id == account_id,
                VoIPDevice.ciphertext.is_not(None),
                VoIPDevice.session_id.not_in(exclude_sessions),
            )
            .order_by(VoIPDevice.id)
            .limit(16)
        )
        if cursor is not None:
            query = query.where(VoIPDevice.id > cursor)
        async with database() as db:
            rows = (await db.execute(query)).all()
        if not rows:
            return
        async with asyncio.TaskGroup() as group:
            for device, session in rows:
                group.create_task(attempt(device, session))
        if len(rows) < 16:
            return
        cursor = rows[-1].id
