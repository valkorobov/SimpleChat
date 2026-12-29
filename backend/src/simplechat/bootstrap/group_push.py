"""One short-lived, neutral invitation. No registration link or room secret in push."""

import asyncio
from datetime import UTC, datetime
from time import time
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import select

from simplechat.bootstrap import transport
from simplechat.bootstrap.group_calls import GroupCalls, rights
from simplechat.bootstrap.notifications import RemoteAccess
from simplechat.calls.api.group_models import GroupCommand
from simplechat.calls.domain.groups import Principal
from simplechat.notifications.infrastructure.apns import APNs
from simplechat.notifications.infrastructure.persistence import (
    PushDevice,
    WebPushState,
    decrypt_subscription,
)
from simplechat.notifications.infrastructure.webpush import WebPush
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError


class Invite(BaseModel):
    room_id: UUID
    account_id: UUID
    sender: UUID
    membership_id: UUID | None
    job_id: UUID


class ActivityCheck(BaseModel):
    account_id: UUID
    session_id: UUID
    room_id: UUID
    endpoint_id: UUID
    seat_id: UUID


def verifier(groups: GroupCalls) -> APIRouter:
    api = APIRouter()

    @api.post("/internal/calls/activity-verify")
    async def verify_activity(body: ActivityCheck) -> dict[str, object] | None:
        if not groups.config.call_activities:
            return None
        # Use the same authorization and effective expiry as a lobby refresh.
        try:
            outcome = await groups.execute(
                body.room_id,
                Principal(body.account_id, body.session_id),
                "snapshot",
                GroupCommand(endpoint_id=body.endpoint_id),
            )
        except AppError as error:
            if error.status in (403, 404):
                return None
            raise
        room = outcome.room
        if (
            not room
            or room.self_id != body.seat_id
            or room.status not in {"approved", "waiting"}
            or not room.admission_expires_at
            or room.admission_expires_at.timestamp() <= time()
        ):
            return None
        return {"status": room.status, "expires_at": room.admission_expires_at}

    @api.post("/internal/calls/group-verify")
    async def verify(invite: Invite) -> bool:
        if not groups.config.invites:
            return False
        room, _ = await groups.store.get(invite.room_id)
        room.expire(time())
        issued = room.invited.get(str(invite.account_id))
        if (
            room.ended
            or room.locked
            or room.orphaned
            or not groups.supports(room)
            or not issued
            or issued.job != invite.job_id
            or issued.sender != invite.sender
            or issued.membership != invite.membership_id
            or str(invite.account_id) in room.banned
        ):
            return False
        records = await rights(room, {invite.sender, invite.account_id}, host=invite.sender)
        sender = records.get(invite.sender)
        info = records.get(invite.account_id)
        return bool(
            sender
            and room.host_for(invite.sender, sender.role)
            and info
            and not info.blocked
            and not info.muted
            and info.membership == invite.membership_id
        )

    return api


def router(
    database: transport.Database,
    web: WebPush | None,
    apns: APNs | None,
    key: bytes,
    pending: set[asyncio.Task[None]],
) -> APIRouter:
    api = APIRouter()

    async def deliver(invite: Invite, now: datetime) -> None:
        secret = AESGCM(key)
        query = (
            select(PushDevice, WebPushState.revision)
            .outerjoin(WebPushState, WebPushState.session_id == PushDevice.session_id)
            .where(PushDevice.account_id == invite.account_id, PushDevice.bound_at <= now)
        )
        async with database() as db:
            devices = (await db.execute(query)).all()
        for device, revision in devices:
            if device.channel == "web":
                if (
                    not web
                    or not web.policy.allows(invite.account_id, now)
                    or not revision
                    or not device.web_key_id
                    or not device.web_message_since
                    or device.web_message_since > now
                ):
                    continue
            elif not apns or device.channel != "apns":
                continue
            if not await RemoteAccess().allowed(
                invite.account_id,
                device.session_id,
                client="web" if device.channel == "web" else "ios",
            ):
                continue
            if not await transport.post(
                "calls", "/internal/calls/group-verify", invite.model_dump()
            ):
                return
            async with database() as db:
                updated = (await db.execute(query.where(PushDevice.id == device.id))).one_or_none()
            if not updated or revision != updated[1] or device.ciphertext != updated[0].ciphertext:
                continue
            body: dict[str, object] = {"kind": "room", "room_id": str(invite.room_id)}
            if device.channel == "web" and web and device.web_key_id:
                subscription = decrypt_subscription(secret, device.id, device.ciphertext)
                result = await web.send(
                    subscription,
                    device.web_key_id,
                    dict(
                        body,
                        v=1,
                        job_id=str(invite.job_id),
                        binding_id=str(device.id),
                        revision=revision,
                    ),
                    30,
                )
            elif apns and device.channel == "apns":
                raw = device.ciphertext
                token = secret.decrypt(raw[:12], raw[12:], device.id.bytes)
                body["aps"] = {
                    "alert": {"title": "SimpleChat", "body": "Приглашение в групповой звонок"}
                }
                result = await apns.send(uuid4(), token.hex(), body)
            else:
                continue
            telemetry.metrics.calls.add(
                1, {"event": "group_push_error" if result.error else "group_push"}
            )

    async def attempt(invite: Invite) -> None:
        try:
            async with asyncio.timeout(12):
                await deliver(invite, datetime.now(UTC))
        except Exception as error:
            telemetry.failure("calls.group_push", error)

    @api.post("/internal/calls/group-invite", status_code=204)
    async def send(invite: Invite) -> None:
        if not (web or apns):
            return
        if len(pending) >= 8:
            raise AppError("service_unavailable", 503)
        task = asyncio.create_task(attempt(invite))
        pending.add(task)
        task.add_done_callback(pending.discard)

    return api
