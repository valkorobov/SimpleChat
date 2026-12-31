"""Calls verifies live authorization before Notifications sends a group or activity push."""

from time import time
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel

from simplechat.bootstrap.group_calls import GroupCalls, rights
from simplechat.calls.api.group_models import GroupCommand
from simplechat.calls.domain.groups import Principal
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
