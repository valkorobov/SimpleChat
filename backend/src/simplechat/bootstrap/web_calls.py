"""Short-lived Web Push invitations. No durable message job can restart a call."""

import asyncio
import os
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import delete, select

from simplechat.bootstrap.notifications import RemoteAccess
from simplechat.bootstrap.transport import post
from simplechat.notifications.application.content import call_display
from simplechat.notifications.infrastructure.persistence import (
    PushDevice,
    WebPushState,
    decrypt_subscription,
    lock_registration,
)
from simplechat.notifications.infrastructure.webpush import WebPush
from simplechat.notifications.infrastructure.worker import Database
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError

# Bound the whole fan-out, including verification RPCs. The ordinary push workers
# and VoIP never wait behind this pool. No queue survives the ringing deadline.
MAX_CALLS = 8
BATCH = 4


class Invitation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: UUID
    call_id: UUID
    started_at: AwareDatetime
    expires_at: AwareDatetime
    requested_media: Literal["audio", "video"]


class Permit(BaseModel):
    job_id: UUID
    retry_token: UUID = Field(repr=False)
    caller_name: str | None = Field(repr=False)
    expires_at: AwareDatetime
    requested_media: Literal["audio", "video"]


def _count(result: str) -> None:
    telemetry.metrics.web_invites.add(1, {"result": result})


def _left(end: datetime) -> float:
    return (end - datetime.now(UTC)).total_seconds()


class WebInvitations:
    def __init__(self, database: Database, web: WebPush | None, key: bytes) -> None:
        self.db = database
        self.sender = web if os.getenv("SIMPLECHAT_WEB_CALL_PUSH") == "1" else None
        self.key = AESGCM(key) if self.sender else None
        self.access = RemoteAccess()
        self.pending: set[asyncio.Task[None]] = set()
        self.router = APIRouter()
        self.router.post("/internal/web-push/ring", status_code=204)(self.ring)

    async def close(self) -> None:
        for task in self.pending:
            task.cancel()
        await asyncio.gather(*self.pending, return_exceptions=True)

    async def ring(self, invite: Invitation) -> None:
        if not self.sender or not self.sender.policy.allows(invite.account_id, invite.started_at):
            _count("disabled")
            return
        if _left(invite.expires_at) < 1 or invite.started_at >= invite.expires_at:
            _count("expired")
            return
        if len(self.pending) >= MAX_CALLS:
            _count("busy")
            raise AppError("service_unavailable", 503)
        task = asyncio.create_task(self._deliver(invite))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    async def _deliver(self, invite: Invitation) -> None:
        cursor: UUID | None = None
        try:
            async with asyncio.timeout(min(10.0, _left(invite.expires_at))):
                while _left(invite.expires_at) >= 1:
                    devices = select(PushDevice.id, PushDevice.session_id).where(
                        PushDevice.channel == "web",
                        PushDevice.account_id == invite.account_id,
                        PushDevice.bound_at <= invite.started_at,
                        PushDevice.web_call_since <= invite.started_at,
                    )
                    if cursor is not None:
                        devices = devices.where(PushDevice.id > cursor)
                    async with self.db() as db:
                        rows = (
                            await db.execute(devices.order_by(PushDevice.id).limit(BATCH))
                        ).all()
                    if not rows:
                        return
                    async with asyncio.TaskGroup() as group:
                        for device_id, session_id in rows:
                            group.create_task(self._attempt(invite, device_id, session_id))
                    if len(rows) < BATCH:
                        return
                    cursor = rows[-1].id
        except TimeoutError:
            _count("timeout")
        except Exception:
            # Neither SQL parameter values nor provider URLs belong in logs.
            _count("error")

    async def _attempt(self, invite: Invitation, device_id: UUID, sid: UUID) -> None:
        try:
            result = await self._send(invite, device_id, sid)
        except TimeoutError:
            result = "timeout"
        except Exception:
            result = "error"
        _count(result)

    async def _send(self, invite: Invitation, device_id: UUID, sid: UUID) -> str:
        assert self.sender and self.key
        retry: UUID | None = None
        binding = (
            select(PushDevice, WebPushState.revision)
            .join(WebPushState, WebPushState.session_id == PushDevice.session_id)
            .where(
                PushDevice.id == device_id,
                PushDevice.channel == "web",
                PushDevice.session_id == sid,
                PushDevice.account_id == invite.account_id,
                PushDevice.bound_at <= invite.started_at,
                PushDevice.web_call_since <= invite.started_at,
            )
        )
        for attempt in range(2):
            if _left(invite.expires_at) < 1:
                return "expired"
            if not await self.access.allowed(invite.account_id, sid, client="web"):
                return "revoked"
            async with self.db() as db:
                before = (await db.execute(binding)).one_or_none()
            if not before:
                return "disabled"
            detailed = before[0].web_mode == "full"
            # Realtime owns the room, the presentation receipts and the
            # cross-replica claim. A GET for a call is not a receipt.
            reply = await post(
                "realtime",
                "/internal/calls/web-push-claim",
                {
                    "account_id": invite.account_id,
                    "call_id": invite.call_id,
                    "session_id": sid,
                    "binding_id": device_id,
                    "detailed": detailed,
                    "retry_token": retry,
                },
            )
            if reply is None:
                return "suppressed"
            permit = Permit.model_validate(reply)
            async with self.db() as db:
                after = (await db.execute(binding)).one_or_none()
            if not after or before[1] != after[1]:
                return "changed"
            device, revision = after._tuple()
            if not device.web_key_id:
                return "disabled"
            subscription = decrypt_subscription(self.key, device_id, device.ciphertext)
            end = min(invite.expires_at, permit.expires_at)
            ttl = min(15, int(_left(end)))
            if ttl < 1:
                return "expired"
            payload: dict[str, object] = {
                "v": 1,
                "kind": "incoming_call",
                "job_id": str(permit.job_id),
                "call_id": str(invite.call_id),
                "binding_id": str(device_id),
                "revision": revision,
                "expires_at": end.isoformat(),
                "requested_media": permit.requested_media,
            }
            if detailed and permit.caller_name:
                payload.update(
                    call_display(permit.caller_name, video=permit.requested_media == "video")
                )
            async with asyncio.timeout(min(3, ttl)):
                outcome = await self.sender.send(subscription, device.web_key_id, payload, ttl)
            if outcome.error is None:
                telemetry.metrics.web_invite_delay.record(max(0.0, -_left(invite.started_at)))
                return "accepted"
            if outcome.invalid:
                await self._invalidate(sid, device_id, revision)
                return "expired_subscription"
            if outcome.error == "web_authorization":
                return "auth_error"
            delay = max(0.25, outcome.minimum_delay)
            if (
                attempt
                or not outcome.retry
                or outcome.error == "web_transport"
                or delay > 2
                or _left(end) <= delay + 1
            ):
                return "failed"
            retry = permit.retry_token
            await asyncio.sleep(delay)
        return "failed"

    async def _invalidate(self, sid: UUID, device_id: UUID, revision: str) -> None:
        async with self.db.begin() as db:
            await lock_registration(db, sid)
            state = await db.get(WebPushState, sid)
            if state is None or state.revision != revision:
                return
            removed = await db.scalar(
                delete(PushDevice)
                .where(
                    PushDevice.id == device_id,
                    PushDevice.session_id == sid,
                    PushDevice.channel == "web",
                )
                .returning(PushDevice.id)
            )
            if removed:
                state.revision = str(uuid4())
