"""Identity's private HTTP contract and Chat's local public directory."""

import asyncio
import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from itertools import batched
from typing import TYPE_CHECKING
from uuid import UUID

from fastapi import APIRouter, Body, Depends
from pydantic import BaseModel, ConfigDict, Field, RootModel, TypeAdapter, ValidationError
from sqlalchemy import BigInteger, DateTime, String, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from simplechat.bootstrap import dead_letters, profile, transport
from simplechat.bootstrap.transport import Event, post
from simplechat.identity.application.ports.inbound import Profile
from simplechat.identity.application.ports.inbound.security import SecurityPreview
from simplechat.identity.domain.sessions import Client, DeviceInfo, Session
from simplechat.shared import telemetry
from simplechat.shared.database import Base
from simplechat.shared.errors import AppError

if TYPE_CHECKING:
    from simplechat.bootstrap.services import Services


class Preview(RootModel[SecurityPreview | None]):
    pass


class Resolve(BaseModel):
    access_token: str = Field(repr=False)
    client: Client
    activity: bool
    expected_id: UUID | None
    ip: str | None


class ResolveInbox(Resolve):
    # Never accept a separate account_id from the caller.
    model_config = ConfigDict(extra="forbid")


class SessionPreview(BaseModel):
    session: Session
    preview: SecurityPreview | None


def session_stats() -> dict[str, int] | None:
    if os.getenv("SIMPLECHAT_SESSION_STATS") != "1":
        return None
    return {
        "resolve": 0,
        "resolve_inbox": 0,
        "security_preview": 0,
        "updated": 0,
        "profile_lookup": 0,
        "profile_export": 0,
        "profile_me": 0,
        "profile_search": 0,
    }


def router(graph: Callable[..., object], stats: dict[str, int] | None) -> APIRouter:
    api = APIRouter(prefix="/internal")
    if stats is not None:

        @api.get("/stats")
        async def counters() -> dict[str, object]:
            assert stats is not None
            return {**stats, "pool": {}}

    async def authenticate(data: Resolve, services: "Services") -> Session:
        session = await services.sessions.resolve(**data.model_dump())
        if stats is not None and services.uow.session.info.get("session_touched"):
            stats["updated"] += 1
        return replace(session, device=DeviceInfo("Unknown", None, None, None))

    @api.post("/resolve")
    async def resolve(data: Resolve, services: "Services" = Depends(graph)) -> Session:
        if stats is not None:
            stats["resolve"] += 1
        return await authenticate(data, services)

    @api.post("/resolve-inbox")
    async def resolve_inbox(
        data: ResolveInbox, services: "Services" = Depends(graph)
    ) -> SessionPreview:
        if stats is not None:
            stats["resolve_inbox"] += 1
        session = await authenticate(data, services)
        # The activity transaction is committed before the read-only snapshot,
        # just as it is when the two HTTP requests are made separately.
        preview = await services.security.preview(session.account_id)
        return SessionPreview(session=session, preview=preview)

    @api.post("/security-preview")
    async def preview(
        account_id: UUID = Body(embed=True), services: "Services" = Depends(graph)
    ) -> Preview:
        if stats is not None:
            stats["security_preview"] += 1
        return Preview(root=await services.security.preview(account_id))

    @api.post("/profiles")
    async def profiles(
        ids: set[UUID] = Body(embed=True), services: "Services" = Depends(graph)
    ) -> list[Profile]:
        async with services.uow.transaction(snapshot=True):
            return list((await services.accounts.profiles(ids)).values())

    return api


async def _fetch[T](
    path: str, data: dict[str, object], response: TypeAdapter[T], *, owner: str = "identity"
) -> T:
    try:
        return response.validate_python(await post(owner, "/internal/" + path, data))
    except ValidationError:
        raise AppError("service_unavailable", 503) from None


_session = TypeAdapter(Session)
_session_preview = TypeAdapter(SessionPreview)
_preview = TypeAdapter(Preview)
_profiles = TypeAdapter(list[profile.Record])
_SNAPSHOT = "/internal/profiles/snapshot"
GROUP = "chat.profiles.v1"


@dataclass(slots=True)
class RemoteSessions:
    owner: str = field(default_factory=transport.session_owner)

    async def resolve(
        self,
        access_token: str,
        client: Client,
        *,
        activity: bool = False,
        expected_id: UUID | None = None,
        ip: str | None = None,
    ) -> Session:
        body = Resolve(
            access_token=access_token,
            client=client,
            activity=activity,
            expected_id=expected_id,
            ip=ip,
        )
        result = await self._request(body)
        if (
            result.client != client
            or result.revoked_at is not None
            or (expected_id is not None and result.session_id != expected_id)
        ):
            raise AppError("service_unavailable", 503)
        return result

    async def _request(self, body: Resolve) -> Session:
        return await _fetch("resolve", body.model_dump(), _session, owner=self.owner)


@dataclass(slots=True)
class InboxSessions(RemoteSessions):
    """FastAPI creates this dependency once per request, shared by actor and list."""

    result: SessionPreview | None = field(default=None, init=False, repr=False)

    async def _request(self, body: Resolve) -> Session:
        self.result = await _fetch(
            "resolve-inbox", body.model_dump(), _session_preview, owner=self.owner
        )
        return self.result.session

    async def preview(self, account_id: UUID) -> SecurityPreview | None:
        if self.result is None or self.result.session.account_id != account_id:
            raise AppError("service_unavailable", 503)
        return self.result.preview


class RemoteSecurity:
    async def preview(self, account_id: UUID) -> SecurityPreview | None:
        return (await _fetch("security-preview", {"account_id": account_id}, _preview)).root


class ChatProfile(Base):
    __tablename__ = "chat_profiles"
    account_id: Mapped[UUID] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(32))
    display_name: Mapped[str] = mapped_column(String(80))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    profile_version: Mapped[int] = mapped_column(BigInteger, server_default="0")


async def _snapshot(ids: set[UUID]) -> list[profile.Record]:
    result: list[profile.Record] = []
    for batch in batched(sorted(ids), profile.PAGE_SIZE, strict=False):
        rows = await _fetch("profiles/snapshot", {"ids": set(batch)}, _profiles)
        seen = {row.account_id for row in rows}
        if len(rows) != len(seen) or not seen.issubset(batch):
            raise AppError("service_unavailable", 503)
        result.extend(sorted(rows, key=lambda row: row.account_id))
    return result


async def _merge(session: AsyncSession, rows: list[profile.Record], at: datetime) -> None:
    if not rows:
        return
    change = insert(ChatProfile).values([{**row.model_dump(), "updated_at": at} for row in rows])
    updated = await session.execute(
        change.on_conflict_do_update(
            index_elements=[ChatProfile.account_id],
            set_={
                field: change.excluded[field]
                for field in ("username", "display_name", "profile_version", "updated_at")
            },
            where=ChatProfile.profile_version < change.excluded.profile_version,
        ).returning(ChatProfile.account_id, ChatProfile.profile_version)
    )
    # Registration (v1) and stale or duplicate events never need a refresh.
    # Commit these hints with the projection, without touching chat sequences.
    changed = [uid for uid, version in updated if version > 1]
    if changed:
        await session.execute(
            text("""
                INSERT INTO service_outbox(topic, key, kind, payload)
                SELECT DISTINCT 'chat.events.v1', peer.account_id, 'user.changed', '{}'::jsonb
                FROM memberships me
                JOIN chats c ON c.id=me.chat_id AND c.closed_at IS NULL
                JOIN memberships peer ON peer.chat_id=c.id AND peer.account_id<>me.account_id
                WHERE me.account_id=ANY(CAST(:ids AS uuid[]))
            """),
            {"ids": changed},
        )


async def _refresh(session: AsyncSession, rows: list[profile.Record]) -> None:
    # Avoid locking an entire group on every member list request. The
    # conditional upsert still fences a newer event racing this initial read.
    current = {
        uid: version
        for uid, version in await session.execute(
            select(ChatProfile.account_id, ChatProfile.profile_version).where(
                ChatProfile.account_id.in_([r.account_id for r in rows])
            )
        )
    }
    newer = [r for r in rows if r.profile_version > current.get(r.account_id, 0)]
    await _merge(session, newer, datetime.now(UTC))


async def project(session: AsyncSession, event: Event) -> None:
    await _merge(session, [profile.record(event)], event.created_at)


async def receive(database: transport.Database, event: Event) -> None:
    if event.kind != "profile.changed":
        return
    if "profile_version" not in event.payload:
        # There is no ordering guarantee for old records. Upgrade before
        # opening a transaction, including during a manual replay.
        try:
            rows = await _snapshot({event.key})
        except AppError as error:
            raise ConnectionError("Identity unavailable") from error
        if not rows:
            raise dead_letters.InvalidRecord("Missing profile")
        event = replace(event, payload=rows[0].model_dump(exclude={"account_id"}))
    await transport.apply_once(database, GROUP, project, event)


async def reconcile(database: transport.Database) -> None:
    # Kafka offsets may already be committed when restoring an older Chat
    # snapshot. Scan by stable ID and never overwrite newer concurrent events.
    after = None
    while True:
        rows = profile.page(await post("identity", _SNAPSHOT, {"after": after}), after)
        if not rows:
            return
        async with database.begin() as session:
            await _refresh(session, rows)
        after = rows[-1].account_id


async def run(database: transport.Database) -> None:
    started = asyncio.Event()
    async with asyncio.TaskGroup() as group:
        group.create_task(
            transport.consume(
                GROUP, ["identity.events.v1"], partial(receive, database), started=started
            )
        )
        await started.wait()
        delay = 1
        while True:
            try:
                await reconcile(database)
            except Exception as error:
                telemetry.failure("chat.profiles.reconcile", error)
                await asyncio.sleep(dead_letters.jitter(delay))
                delay = min(delay * 2, 60)
            else:
                telemetry.log("chat.profiles.reconciled")
                break


class Directory:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def profiles(self, account_ids: set[UUID]) -> dict[UUID, Profile]:
        rows = await self.session.scalars(
            select(ChatProfile).where(ChatProfile.account_id.in_(account_ids))
        )
        return {r.account_id: Profile(r.account_id, r.username, r.display_name) for r in rows}

    async def prepare(self, ids: set[UUID]) -> None:
        # A first interaction may race the registration event. Never hold a
        # conversation lock or database connection during this request.
        async with self.session.begin():
            known = await self.session.scalars(
                select(ChatProfile.account_id).where(
                    ChatProfile.account_id.in_(ids), ChatProfile.profile_version > 0
                )
            )
            missing = ids.difference(known)
        if missing:
            await self._refresh_profiles(missing, required=False)

    async def refresh_members(self, ids: set[UUID]) -> None:
        # A partial response must not authorize stale mention labels.
        await self._refresh_profiles(ids, required=True)

    async def _refresh_profiles(self, ids: set[UUID], *, required: bool) -> None:
        if self.session.in_transaction():
            raise RuntimeError("Refresh profiles before entering a Chat transaction")
        rows = await _snapshot(ids)
        if required and len(rows) != len(ids):
            raise AppError("service_unavailable", 503)
        if rows:
            async with self.session.begin():
                await _refresh(self.session, rows)
