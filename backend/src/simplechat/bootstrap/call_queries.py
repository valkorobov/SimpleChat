"""Access checks owned by Chat and Identity."""

from uuid import UUID

from fastapi import APIRouter, Body
from pydantic import TypeAdapter
from sqlalchemy import text

from simplechat.bootstrap import transport
from simplechat.calls.domain import Participants
from simplechat.calls.domain.groups import AccessRecord
from simplechat.shared.errors import AppError


def chat_router(database: transport.Database) -> APIRouter:
    router = APIRouter()
    result_type = TypeAdapter(Participants)

    @router.post("/internal/calls/group-rights")
    async def rights(
        organizer: UUID = Body(),
        accounts: list[UUID] = Body(max_length=64),
        chat: UUID | None = Body(None),
        audience: bool = Body(False),
    ) -> dict[UUID, AccessRecord]:
        async with database() as db:
            if chat and not await db.scalar(
                text("SELECT 1 FROM chats WHERE id=:id AND kind='group' AND closed_at IS NULL"),
                {"id": chat},
            ):
                raise AppError("room_unavailable", 404)
            rows = await db.execute(
                text("""
                SELECT p.account_id,p.display_name,m.id,m.role,
                       CASE WHEN m.id IS NOT NULL THEN m.muted OR m.hidden
                       ELSE NOT EXISTS (
                           SELECT 1 FROM direct_chats d
                           JOIN memberships recipient ON recipient.chat_id=d.chat_id
                                 AND recipient.account_id=p.account_id
                           JOIN chats c ON c.id=d.chat_id
                           WHERE d.first_account_id=LEAST(CAST(:host AS uuid),p.account_id)
                             AND d.second_account_id=GREATEST(CAST(:host AS uuid),p.account_id)
                             AND NOT recipient.muted AND NOT recipient.hidden AND c.last_event_seq>0
                       ) END AS muted,
                       EXISTS (SELECT 1 FROM user_blocks b WHERE
                         (b.blocker_id=p.account_id AND b.blocked_id=:host)
                         OR (b.blocker_id=:host AND b.blocked_id=p.account_id)) AS blocked
                FROM chat_profiles p
                LEFT JOIN memberships m ON m.account_id=p.account_id AND m.chat_id=CAST(:chat AS uuid)
                WHERE p.account_id=ANY(CAST(:ids AS uuid[])) OR (:audience AND m.id IS NOT NULL)
            """),
                {"host": organizer, "chat": chat, "ids": accounts, "audience": audience},
            )
            return {
                r.account_id: AccessRecord(r.display_name, r.id, r.role, r.blocked, bool(r.muted))
                for r in rows
            }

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

    @router.post("/internal/calls/group-live")
    async def group_live(bindings: dict[UUID, UUID]) -> list[UUID]:
        if not 1 <= len(bindings) <= 32:
            return []
        async with database() as db:
            rows = await db.execute(
                text("""
                SELECT id,account_id FROM sessions WHERE id=ANY(CAST(:ids AS uuid[]))
                AND revoked_at IS NULL AND last_user_activity_at>now()-interval '2160 hours'
            """),
                {"ids": list(bindings)},
            )
            return [row.id for row in rows if bindings[row.id] == row.account_id]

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
