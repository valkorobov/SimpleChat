"""Internal push projections run in the database of the service owning the data."""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import text

from simplechat.bootstrap.push_content import (
    MembershipContent,
    MessageContent,
    SecurityContent,
    message_content,
    security_content,
)
from simplechat.bootstrap.transport import Database

PAGE = 256
type Client = Literal["ios", "web"]


@dataclass(frozen=True, slots=True)
class MessageAlert:
    chat_id: UUID
    content: MessageContent | None


@dataclass(frozen=True, slots=True)
class MembershipAlert:
    chat_id: UUID
    content: MembershipContent | None


@dataclass(frozen=True, slots=True)
class SecurityAlert:
    login: bool
    content: SecurityContent | None


class SessionCheck(BaseModel):
    account_id: UUID
    session_id: UUID
    client: Client = "ios"
    generation: int | None = None
    event_id: int | None = None


class MessageCheck(BaseModel):
    account_id: UUID
    message_id: UUID
    membership_id: UUID
    detailed: bool = False


class MembershipCheck(BaseModel):
    account_id: UUID
    membership_id: UUID
    membership_seq: int = Field(gt=0, le=2**63 - 1)
    detailed: bool = False


class SecurityCheck(BaseModel):
    account_id: UUID
    session_id: UUID
    client: Client = "ios"
    event_id: int
    detailed: bool = False


class SessionBatch(BaseModel):
    sessions: list[UUID] = Field(max_length=PAGE)
    client: Client = "ios"


def identity_router(database: Database) -> APIRouter:
    router = APIRouter(prefix="/internal/push")

    @router.post("/session")
    async def session_visible(check: SessionCheck) -> bool:
        # Binding requires a current generation. Push to a dormant client only
        # requires a live session, as its short-lived access token can expire.
        async with database.begin() as db:
            return bool(
                await db.scalar(
                    text("""
                        SELECT EXISTS (
                            SELECT 1 FROM sessions s
                            WHERE s.id=:session_id AND s.account_id=:account_id
                            AND s.client=:client AND s.revoked_at IS NULL
                            AND s.last_user_activity_at > now()-interval '2160 hours'
                            AND (CAST(:generation AS integer) IS NULL
                                OR (s.generation=:generation AND s.access_expires_at>now()))
                            AND (CAST(:event_id AS bigint) IS NULL OR EXISTS (
                                SELECT 1 FROM security_events e
                                LEFT JOIN security_preferences p ON p.account_id=e.account_id
                                WHERE e.account_id=s.account_id AND e.id=:event_id
                                AND e.important AND NOT e.superseded
                                AND e.id>coalesce(p.last_read_id,0)
                                AND e.created_at>now()-interval '2160 hours'
                            ))
                        )
                    """),
                    check.model_dump(),
                )
            )

    @router.post("/security")
    async def security(check: SecurityCheck) -> SecurityAlert | None:
        # A newly created session can advance the shared read cursor. This must
        # not suppress the login warning on the owner's existing installations.
        async with database.begin() as db:
            result = await db.execute(
                text("""
                    SELECT e.kind='login' AS login,
                        CASE WHEN :detailed AND e.kind='login' THEN e.device_name END AS device,
                        CASE WHEN :detailed AND e.kind='login' THEN e.os END AS os
                    FROM security_events e
                    JOIN sessions s ON s.id=:session_id AND s.account_id=e.account_id
                    LEFT JOIN security_preferences p ON p.account_id=e.account_id
                    WHERE e.id=:event_id AND e.account_id=:account_id
                      AND s.client=:client AND s.revoked_at IS NULL
                      AND s.last_user_activity_at>now()-interval '2160 hours'
                      AND e.important AND NOT e.superseded
                      AND e.created_at>now()-interval '2160 hours'
                      AND CASE WHEN e.kind='login' THEN e.session_id IS DISTINCT FROM s.id
                               ELSE e.id>coalesce(p.last_read_id,0) END
                """),
                check.model_dump(),
            )
            row = result.one_or_none()
        if row is None:
            return None
        return SecurityAlert(
            row.login, security_content(row.device, row.os) if row.device else None
        )

    @router.post("/inactive")
    async def inactive(check: SessionBatch) -> list[UUID]:
        async with database.begin() as db:
            rows = await db.scalars(
                text("""
                    SELECT sid FROM unnest(CAST(:ids AS uuid[])) AS sid
                    WHERE NOT EXISTS (
                        SELECT 1 FROM sessions s WHERE s.id=sid AND s.client=:client
                        AND s.revoked_at IS NULL
                        AND s.last_user_activity_at>now()-interval '2160 hours'
                    )
                """),
                {"ids": check.sessions, "client": check.client},
            )
            return list(rows)

    return router


def chat_router(database: Database) -> APIRouter:
    router = APIRouter(prefix="/internal/push")

    @router.post("/message")
    async def message(check: MessageCheck) -> MessageAlert | None:
        async with database.begin() as db:
            result = await db.execute(
                text("""
                    SELECT m.chat_id, p.display_name AS author,
                        CASE WHEN :detailed AND c.kind='group' THEN c.title END AS group_title,
                        CASE WHEN :detailed THEN msg.kind END AS kind,
                        CASE WHEN :detailed THEN msg.text END AS body,
                        CASE WHEN :detailed THEN msg.mentions END AS mentions,
                        :detailed AND msg.reply_to_message_id IS NOT NULL AS is_reply
                    FROM messages msg
                    JOIN memberships m ON m.id=:membership_id AND m.chat_id=msg.chat_id
                    JOIN chats c ON c.id=m.chat_id
                    LEFT JOIN chat_profiles p ON :detailed AND p.account_id=msg.sender_id
                    WHERE msg.id=:message_id AND m.account_id=:account_id
                    AND c.closed_at IS NULL AND NOT m.muted AND NOT m.hidden
                    AND msg.deleted_at IS NULL AND msg.created_seq>m.last_read_seq
                    AND msg.sender_id<>m.account_id
                    AND (c.kind='group' OR NOT EXISTS (
                        SELECT 1 FROM user_blocks b WHERE
                            (b.blocker_id=m.account_id AND b.blocked_id=msg.sender_id)
                            OR (b.blocker_id=msg.sender_id AND b.blocked_id=m.account_id)
                    ))
                """),
                check.model_dump(),
            )
            row = result.one_or_none()
        if row is None:
            return None
        content = None
        if row.author:
            content = message_content(
                author=row.author,
                group_title=row.group_title,
                kind=row.kind,
                text=row.body,
                is_reply=row.is_reply,
                mentions=row.mentions,
            )
        return MessageAlert(row.chat_id, content)

    @router.post("/chat")
    async def message_chat(check: MessageCheck) -> UUID | None:
        # Compatibility with workers from before the preview rollout.
        result = await message(check.model_copy(update={"detailed": False}))
        return result.chat_id if result else None

    @router.post("/membership")
    async def membership(check: MembershipCheck) -> MembershipAlert | None:
        async with database.begin() as db:
            result = await db.execute(
                text("""
                    SELECT m.chat_id, e.membership_action AS action, p.display_name AS name,
                        CASE WHEN :detailed THEN c.title END AS group_title
                    FROM memberships m
                    JOIN chats c ON c.id=m.chat_id
                    JOIN chat_events e ON e.chat_id=m.chat_id AND e.seq=:membership_seq
                    LEFT JOIN chat_profiles p ON :detailed AND p.account_id=e.entity_id
                    WHERE m.id=:membership_id AND m.account_id=:account_id
                      AND c.kind='group' AND c.closed_at IS NULL AND NOT m.muted AND NOT m.hidden
                      AND e.kind='membership.changed' AND e.entity_id<>m.account_id
                      AND (
                        (e.membership_action='joined' AND EXISTS (
                            SELECT 1 FROM memberships joined
                            WHERE joined.id=e.subject_membership_id AND joined.chat_id=m.chat_id
                              AND joined.account_id=e.entity_id
                        ))
                        OR (e.membership_action='removed' AND EXISTS (
                            SELECT 1 FROM membership_history h
                            WHERE h.id=e.subject_membership_id AND h.chat_id=m.chat_id
                              AND h.account_id=e.entity_id
                        ) AND NOT EXISTS (
                            SELECT 1 FROM chat_events later
                            WHERE later.chat_id=m.chat_id AND later.entity_id=e.entity_id
                              AND later.membership_action='joined' AND later.seq>e.seq
                        ))
                      )
                """),
                check.model_dump(),
            )
            row = result.one_or_none()
        if row is None:
            return None
        content = MembershipContent(row.group_title, row.name, row.action) if row.name else None
        return MembershipAlert(row.chat_id, content)

    return router
