"""HTTP and Kafka adapters for the public directory."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap import dead_letters, transport
from simplechat.identity.api.http import profile_router
from simplechat.identity.application.ports.inbound import Profile, PublishedProfile
from simplechat.identity.domain import InvalidField, normalize_username
from simplechat.profile.application import PAGE_SIZE, Directory, Entry
from simplechat.profile.infrastructure.persistence import SqlProjection, upsert
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError

if TYPE_CHECKING:
    from simplechat.bootstrap.services import Services

GROUP = "profile.directory.v1"
PREFIX = "/internal/profiles"


class ByAccount(BaseModel, extra="forbid"):
    account_id: UUID


class ByName(BaseModel, extra="forbid"):
    username: str = Field(pattern=r"^[a-z0-9_]{4,32}$")


class Export(BaseModel, extra="forbid"):
    after: UUID | None = None


class ByAccounts(BaseModel, extra="forbid"):
    ids: set[UUID] = Field(min_length=1, max_length=PAGE_SIZE)


class Cursor(BaseModel, extra="forbid"):
    after: UUID | None


def identity_router(graph: Callable[..., object]) -> APIRouter:
    api = APIRouter(prefix=PREFIX)

    @api.post("/lookup")
    async def lookup(
        data: ByAccount | ByName, services: "Services" = Depends(graph)
    ) -> PublishedProfile:
        key = data.account_id if isinstance(data, ByAccount) else data.username
        return await services.accounts.published(key)

    @api.post("/export")
    async def export(data: Export, services: "Services" = Depends(graph)) -> list[PublishedProfile]:
        return await services.accounts.export_profiles(data.after, PAGE_SIZE)

    @api.post("/snapshot")
    async def snapshot(
        data: ByAccounts | Cursor, services: "Services" = Depends(graph)
    ) -> list[PublishedProfile]:
        # Chat's scoped credential cannot query by username. The legacy
        # /internal/profiles contract stays unchanged for old consumers.
        if isinstance(data, ByAccounts):
            return await services.accounts.published_profiles(data.ids)
        return await services.accounts.export_profiles(data.after, PAGE_SIZE)

    return api


class Record(ByAccount, ByName):
    display_name: str = Field(min_length=1, max_length=80)
    profile_version: int = Field(strict=True, gt=0, le=2**63 - 1)

    def entry(self) -> Entry:
        return Entry(self.account_id, self.username, self.display_name, self.profile_version)


_page = TypeAdapter(list[Record])


def page(data: object, after: UUID | None) -> list[Record]:
    rows = _page.validate_python(data)
    if len(rows) > PAGE_SIZE:
        raise ValueError("Oversized profile page")
    for row in rows:
        if after is not None and row.account_id <= after:
            raise ValueError("Unordered profile page")
        after = row.account_id
    return rows


class Identity:
    @staticmethod
    async def lookup(key: UUID | str) -> Entry:
        body = {"account_id": key} if isinstance(key, UUID) else {"username": key}
        try:
            data = await transport.post("identity", PREFIX + "/lookup", body)
            row = Record.model_validate(data)
            if (row.account_id if isinstance(key, UUID) else row.username) == key:
                return row.entry()
        except AppError as error:
            if error.status == 404 and error.code == "profile_not_found":
                raise
        except ValidationError:
            pass
        raise AppError("service_unavailable", 503)

    @staticmethod
    async def page(after: UUID | None) -> list[Entry]:
        data = await transport.post("identity", PREFIX + "/export", {"after": after})
        return [row.entry() for row in page(data, after)]


@dataclass(slots=True)
class PublicReader:
    directory: Directory

    async def _profile(self, key: UUID | str) -> Profile:
        row = await self.directory.lookup(key)
        return Profile(row.account_id, row.username, row.display_name)

    async def find_profile(self, username: str) -> Profile:
        try:
            name = normalize_username(username)
        except InvalidField as error:
            raise AppError(str(error), 422) from None
        return await self._profile(name)

    async def me(self, actor_id: UUID) -> Profile:
        return await self._profile(actor_id)


def router(database: transport.Database, actor: Callable[..., object]) -> APIRouter:
    reader = PublicReader(Directory(Identity(), SqlProjection(database)))

    async def get_reader() -> PublicReader:
        return reader

    return profile_router(get_reader, actor)


def record(event: transport.Event) -> Record:
    try:
        return Record(account_id=event.key, **event.payload)
    except (ValidationError, TypeError):
        raise dead_letters.InvalidRecord("Invalid public profile payload") from None


async def project(session: AsyncSession, event: transport.Event) -> None:
    await upsert(session, [record(event).entry()])


async def receive(database: transport.Database, event: transport.Event) -> None:
    if event.kind != "profile.changed":
        return
    if "profile_version" not in event.payload:
        # Older records have no ordering guarantee. Read the current version
        # before claiming the original event, with no SQL transaction open.
        try:
            row = await Identity.lookup(event.key)
        except AppError as error:
            if error.status == 503:
                raise ConnectionError("Identity unavailable") from None
            raise
        event = replace(
            event,
            payload={
                "username": row.username,
                "display_name": row.display_name,
                "profile_version": row.profile_version,
            },
        )
    await transport.apply_once(database, GROUP, project, event)


async def _reconcile(database: transport.Database, started: asyncio.Event) -> None:
    await started.wait()
    directory = Directory(Identity(), SqlProjection(database))
    delay = 1
    while True:
        try:
            await directory.reconcile()
        except Exception as error:
            telemetry.failure("profile.reconcile", error)
            await asyncio.sleep(dead_letters.jitter(delay))
            delay = min(delay * 2, 60)
        else:
            telemetry.log("profile.reconciled")
            delay = 1
            await asyncio.sleep(900)


@asynccontextmanager
async def running(database: transport.Database) -> AsyncIterator[None]:
    # HTTP remains available via Identity while Kafka is down or the projection
    # is rebuilding. Start the scan only after joining the consumer group.
    started = asyncio.Event()
    async with asyncio.TaskGroup() as group:
        consumer = group.create_task(
            transport.consume(
                GROUP, ["identity.events.v1"], partial(receive, database), started=started
            )
        )
        scan = group.create_task(_reconcile(database, started))
        try:
            yield
        finally:
            scan.cancel()
            consumer.cancel()
