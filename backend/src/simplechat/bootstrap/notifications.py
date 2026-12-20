"""Split Notifications. Each internal query runs with its data owner's credentials."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap.transport import Event, consume_once, post
from simplechat.notifications.infrastructure.apns import APNs
from simplechat.notifications.infrastructure.persistence import (
    PushDevice,
    PushJob,
    SqlPushStore,
    lock_registration,
    schedule,
)
from simplechat.notifications.infrastructure.worker import Database, worker
from simplechat.shared.errors import AppError

logger = logging.getLogger(__name__)
COMMANDS = "notification.commands.v1"
IDENTITY = "identity.events.v1"
PAGE = 256


class SessionCheck(BaseModel):
    account_id: UUID
    session_id: UUID
    generation: int | None = None
    event_id: int | None = None


class MessageCheck(BaseModel):
    account_id: UUID
    message_id: UUID
    membership_id: UUID


class SessionBatch(BaseModel):
    sessions: list[UUID] = Field(max_length=PAGE)


def identity_router(database: Database) -> APIRouter:
    router = APIRouter(prefix="/internal/push")

    @router.post("/session")
    async def session_visible(check: SessionCheck) -> bool:
        # Binding requires a current generation. Push to a dormant iPhone only
        # requires a live session, as its short-lived access token can expire.
        async with database.begin() as db:
            return bool(
                await db.scalar(
                    text("""
                        SELECT EXISTS (
                            SELECT 1 FROM sessions s
                            WHERE s.id=:session_id AND s.account_id=:account_id
                            AND s.client='ios' AND s.revoked_at IS NULL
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

    @router.post("/inactive")
    async def inactive(check: SessionBatch) -> list[UUID]:
        async with database.begin() as db:
            rows = await db.scalars(
                text("""
                    SELECT sid FROM unnest(CAST(:ids AS uuid[])) AS sid
                    WHERE NOT EXISTS (
                        SELECT 1 FROM sessions s WHERE s.id=sid AND s.client='ios'
                        AND s.revoked_at IS NULL
                        AND s.last_user_activity_at>now()-interval '2160 hours'
                    )
                """),
                {"ids": check.sessions},
            )
            return list(rows)

    return router


def chat_router(database: Database) -> APIRouter:
    router = APIRouter(prefix="/internal/push")

    @router.post("/chat")
    async def message_chat(check: MessageCheck) -> UUID | None:
        async with database.begin() as db:
            chat: UUID | None = await db.scalar(
                text("""
                    SELECT m.chat_id FROM messages msg
                    JOIN memberships m ON m.id=:membership_id AND m.chat_id=msg.chat_id
                    JOIN chats c ON c.id=m.chat_id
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
            return chat

    return router


class RemoteAccess:
    async def allowed(
        self,
        account_id: UUID,
        session_id: UUID,
        *,
        generation: int | None = None,
        event_id: int | None = None,
    ) -> bool:
        body = SessionCheck(
            account_id=account_id, session_id=session_id, generation=generation, event_id=event_id
        )
        result = await post("identity", "/internal/push/session", body.model_dump(mode="json"))
        if not isinstance(result, bool):
            raise AppError("identity_unavailable", 503)
        return result

    async def message_chat(
        self, account_id: UUID, message_id: UUID, membership_id: UUID
    ) -> UUID | None:
        body = MessageCheck(
            account_id=account_id, message_id=message_id, membership_id=membership_id
        )
        result = await post("chat", "/internal/push/chat", body.model_dump(mode="json"))
        if result is None:
            return None
        try:
            return UUID(str(result))
        except ValueError as exc:
            raise AppError("chat_unavailable", 503) from exc


def store(session: AsyncSession, key: bytes) -> SqlPushStore:
    return SqlPushStore(session, AESGCM(key), RemoteAccess())


async def handle(session: AsyncSession, event: Event) -> None:
    """Run inside the consumer's inbox transaction. Never send APNs inline."""
    data = event.payload
    if event.topic == IDENTITY and event.kind == "session.revoked":
        sid = UUID(data["session_id"])
        await lock_registration(session, sid)
        await session.execute(
            delete(PushDevice).where(
                PushDevice.session_id == sid, PushDevice.account_id == event.key
            )
        )
    elif event.topic == COMMANDS and event.kind == "push.message":
        await schedule(
            session,
            event.key,
            event.created_at,
            message_id=UUID(data["message_id"]),
            membership_id=UUID(data["membership_id"]),
        )
    elif event.topic == COMMANDS and event.kind == "push.security":
        await schedule(
            session,
            event.key,
            event.created_at,
            event_id=int(data["security_event_id"]),
        )


async def prune(database: Database) -> None:
    async with database.begin() as db:
        await db.execute(
            delete(PushJob).where(PushJob.created_at <= func.now() - timedelta(hours=24))
        )
    # Expiry through inactivity does not necessarily generate a revocation.
    cursor: UUID | None = None
    while True:
        query = select(PushDevice.session_id).order_by(PushDevice.session_id).limit(PAGE)
        if cursor is not None:
            query = query.where(PushDevice.session_id > cursor)
        async with database.begin() as db:
            ids = list(await db.scalars(query))
        if not ids:
            return
        result = await post(
            "identity", "/internal/push/inactive", {"sessions": list(map(str, ids))}
        )
        if not isinstance(result, list):
            raise AppError("identity_unavailable", 503)
        expired = [sid for sid in ids if str(sid) in result]
        if expired:
            async with database.begin() as db:
                await db.execute(delete(PushDevice).where(PushDevice.session_id.in_(expired)))
        cursor = ids[-1]
        if len(ids) < PAGE:
            return


async def _cleanup(database: Database) -> None:
    while True:
        try:
            await prune(database)
        except (AppError, SQLAlchemyError, OSError, TimeoutError):
            logger.warning("Notification cleanup unavailable, retrying on next interval")
        await asyncio.sleep(60)


@asynccontextmanager
async def running(database: Database, apns: APNs | None, key: bytes) -> AsyncIterator[None]:
    async with asyncio.TaskGroup() as group:
        consumer = group.create_task(
            consume_once(database, "notifications.v1", [COMMANDS, IDENTITY], handle)
        )
        cleanup = group.create_task(_cleanup(database))
        push = (
            group.create_task(worker(database, apns, AESGCM(key), RemoteAccess())) if apns else None
        )
        try:
            yield
        finally:
            consumer.cancel()
            cleanup.cancel()
            if push:
                push.cancel()
