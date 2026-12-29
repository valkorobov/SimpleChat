"""One ActivityKit token belongs to one iOS session and one short-lived application."""

import asyncio
import hashlib
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, Depends
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from simplechat.bootstrap import transport
from simplechat.bootstrap.group_push import ActivityCheck
from simplechat.bootstrap.notifications import RemoteAccess
from simplechat.calls.domain.groups import QUEUE, RESERVE
from simplechat.notifications.api.http import CallActivityRegistration
from simplechat.notifications.application.use_cases import Principal
from simplechat.notifications.infrastructure.apns import APNs
from simplechat.notifications.infrastructure.persistence import CallActivity, lock_registration
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError


class Admission(BaseModel):
    status: Literal["waiting", "approved"]
    expires_at: AwareDatetime


class AdmissionChanges(BaseModel):
    seats: list[UUID] = Field(min_length=1, max_length=QUEUE)


async def _check(body: ActivityCheck) -> Admission | None:
    data = await transport.post("calls", "/internal/calls/activity-verify", body.model_dump())
    return Admission.model_validate(data) if data else None


class CallActivities:
    def __init__(self, database: transport.Database, apns: APNs | None, key: bytes) -> None:
        self.db = database
        self.sender = apns if os.getenv("SIMPLECHAT_CALL_ACTIVITIES") == "1" else None
        self.key = AESGCM(key) if self.sender else None
        self.access = RemoteAccess()
        self.pending: set[asyncio.Task[None]] = set()
        self.slots = asyncio.Semaphore(8)
        self.router = APIRouter()
        self.router.post("/internal/calls/activity-changed", status_code=204)(self.changed)

    def public(self, passive: Callable[..., object]) -> APIRouter:
        router = APIRouter(prefix="/notifications", tags=["notifications"])
        path = "/call-activities/{binding_id}"

        @router.put(path, status_code=204)
        async def register_call_activity(
            binding_id: UUID,
            body: CallActivityRegistration,
            principal: Annotated[Principal, Depends(passive)],
        ) -> None:
            if principal.client != "ios":
                raise AppError("forbidden", 403)
            if not self.sender:
                raise AppError("push_unavailable", 503)
            try:
                await self.register(binding_id, body, principal)
            except IntegrityError:
                # A token or seat cannot be reassigned to a different binding.
                raise AppError("room_conflict", 409) from None
            # Re-read after the commit in case approval raced token issuance.
            self.schedule([body.seat_id])

        @router.delete(path, status_code=204)
        async def remove_call_activity(
            binding_id: UUID,
            principal: Annotated[Principal, Depends(passive)],
        ) -> None:
            if principal.client != "ios":
                raise AppError("forbidden", 403)
            async with self.db.begin() as db:
                await lock_registration(db, principal.session_id)
                await db.execute(
                    delete(CallActivity).where(
                        CallActivity.id == binding_id,
                        CallActivity.session_id == principal.session_id,
                        CallActivity.account_id == principal.account_id,
                    )
                )

        return router

    async def register(
        self, binding_id: UUID, body: CallActivityRegistration, principal: Principal
    ) -> None:
        assert self.key
        owner = ActivityCheck(
            account_id=principal.account_id,
            session_id=principal.session_id,
            room_id=body.room_id,
            endpoint_id=body.endpoint_id,
            seat_id=body.seat_id,
        )
        token = bytes.fromhex(body.token)
        digest = hashlib.sha256(token).digest()
        async with self.db.begin() as db:
            await lock_registration(db, owner.session_id)
            if not await self.access.allowed(
                owner.account_id, owner.session_id, generation=principal.generation
            ):
                raise AppError("unauthorized", 401)
            state = await _check(owner)
            if state is None:
                raise AppError("room_unavailable", 404)
            row = await db.get(CallActivity, binding_id, with_for_update=True)
            if row:
                if (
                    ActivityCheck.model_validate(row, from_attributes=True) != owner
                    or row.version > body.version
                    or (row.version == body.version and row.digest != digest)
                ):
                    raise AppError("room_conflict", 409)
                if row.version == body.version:
                    return
                if row.digest == digest:
                    row.version = body.version
                    if row.approved_version is not None:
                        row.approved_version = body.version
                    return
            else:
                row = CallActivity(id=binding_id, **owner.model_dump())
                db.add(row)
            nonce = os.urandom(12)
            row.digest = digest
            row.ciphertext = nonce + self.key.encrypt(nonce, token, b"activity:" + binding_id.bytes)
            row.version = body.version
            # Keep a short grace period for late approvals and the final 'end'
            # from the existing reconciliation sweep even if the request expired.
            row.expires_at = state.expires_at + timedelta(seconds=RESERVE)

    async def close(self) -> None:
        for task in self.pending:
            task.cancel()
        await asyncio.gather(*self.pending, return_exceptions=True)

    async def changed(self, changes: AdmissionChanges) -> None:
        self.schedule(changes.seats)

    def schedule(self, seats: list[UUID]) -> None:
        if not self.sender:
            return
        if len(self.pending) >= 8:
            telemetry.metrics.calls.add(1, {"event": "activity_busy"})
            return
        task = asyncio.create_task(self._notify(seats))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    async def _notify(self, seats: list[UUID]) -> None:
        try:
            async with self.db() as db:
                rows = list(
                    await db.scalars(
                        select(CallActivity).where(
                            CallActivity.seat_id.in_(seats),
                            CallActivity.expires_at > datetime.now(UTC),
                        )
                    )
                )
            await asyncio.gather(*(self._attempt(row) for row in rows))
        except Exception as error:
            telemetry.failure("calls.activity", error)

    async def _attempt(self, row: CallActivity) -> None:
        try:
            async with asyncio.timeout(10), self.slots:
                await self._send(row)
        except Exception as error:
            telemetry.failure("calls.activity", error)

    async def _send(self, row: CallActivity) -> None:
        assert self.sender and self.key
        if not await self.access.allowed(row.account_id, row.session_id):
            return
        state = await _check(ActivityCheck.model_validate(row, from_attributes=True))
        if state and state.status == "waiting":
            return
        # The hint is never authoritative. Claim only this version after both
        # checks. A stale delivery or 410 can't invalidate a replacement token.
        current = (
            CallActivity.id == row.id,
            CallActivity.version == row.version,
            CallActivity.ciphertext == row.ciphertext,
        )
        deadline = int(state.expires_at.timestamp()) if state else None
        async with self.db.begin() as db:
            if state:
                claim = await db.scalar(
                    update(CallActivity)
                    .where(*current, CallActivity.approved_version.is_distinct_from(row.version))
                    .values(
                        approved_version=row.version,
                        expires_at=state.expires_at + timedelta(seconds=RESERVE),
                    )
                    .returning(CallActivity.id)
                )
            else:
                claim = await db.scalar(
                    delete(CallActivity).where(*current).returning(CallActivity.id)
                )
            if not claim:
                return
        raw = row.ciphertext
        token = self.key.decrypt(raw[:12], raw[12:], b"activity:" + row.id.bytes)
        result = await self.sender.send_admission(
            uuid4(), token.hex(), deadline, alert=row.approved_version is None
        )
        if result.invalid:
            async with self.db.begin() as db:
                await db.execute(delete(CallActivity).where(*current))
        telemetry.metrics.calls.add(
            1, {"event": "activity_failed" if result.error else "activity_sent"}
        )
