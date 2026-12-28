"""Access checks owned by Chat and Identity."""

from uuid import UUID

from fastapi import APIRouter, Body
from pydantic import TypeAdapter
from sqlalchemy import text

from simplechat.bootstrap import transport
from simplechat.calls.domain import Participants
from simplechat.shared.errors import AppError


def chat_router(database: transport.Database) -> APIRouter:
    router = APIRouter()
    result_type = TypeAdapter(Participants)

    @router.post("/internal/calls/peers")
    async def participants(
        chat_id: UUID = Body(), account_id: UUID = Body(), membership_id: UUID = Body()
    ) -> Participants:
        # A read grant survives a block. Require the actual direct pair, active
        # memberships, a nonempty conversation and no block in either direction.
        async with database() as db:
            result = await db.execute(
                text("""
                SELECT peer.account_id AS recipient, peer.muted OR peer.hidden AS muted,
                       p.display_name AS caller_name, q.display_name AS recipient_name
                FROM direct_chats d
                JOIN chats c ON c.id=d.chat_id
                JOIN memberships me ON me.chat_id=c.id AND me.account_id=:account_id
                JOIN memberships peer ON peer.chat_id=c.id AND peer.account_id=CASE
                     WHEN d.first_account_id=me.account_id THEN d.second_account_id
                     ELSE d.first_account_id END
                JOIN chat_profiles p ON p.account_id=me.account_id
                JOIN chat_profiles q ON q.account_id=peer.account_id
                WHERE c.id=:chat_id AND me.id=:membership_id AND c.closed_at IS NULL
                    AND c.last_event_seq>0 AND me.account_id IN (d.first_account_id,d.second_account_id)
                    AND NOT EXISTS (SELECT 1 FROM user_blocks b WHERE
                     (b.blocker_id=me.account_id AND b.blocked_id=peer.account_id)
                     OR (b.blocker_id=peer.account_id AND b.blocked_id=me.account_id))
                """),
                {"chat_id": chat_id, "membership_id": membership_id, "account_id": account_id},
            )
            row = result.mappings().one_or_none()
        if row is None:
            raise AppError("call_unavailable", 403)
        return result_type.validate_python(dict(row))

    return router


def identity_router(database: transport.Database) -> APIRouter:
    router = APIRouter()

    @router.post("/internal/calls/live")
    async def live(bindings: dict[UUID, UUID]) -> bool:
        if not 1 <= len(bindings) <= 2:
            return False
        async with database() as db:
            rows = await db.execute(
                text("""
                SELECT id,account_id FROM sessions WHERE id=ANY(CAST(:ids AS uuid[]))
                AND revoked_at IS NULL AND last_user_activity_at>now()-interval '2160 hours'
            """),
                {"ids": list(bindings)},
            )
            return {row.id: row.account_id for row in rows} == bindings

    return router
