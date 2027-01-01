"""Identity profile RPCs and validation of profile records consumed by Chat."""

from collections.abc import Callable
from typing import TYPE_CHECKING
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from simplechat.bootstrap import dead_letters, transport
from simplechat.identity.application.ports.inbound import PublishedProfile

if TYPE_CHECKING:
    from simplechat.bootstrap.services import Services

PAGE_SIZE = 250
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


def identity_router(graph: Callable[..., object], stats: dict[str, int] | None = None) -> APIRouter:
    api = APIRouter(prefix=PREFIX)

    @api.post("/lookup")
    async def lookup(
        data: ByAccount | ByName, services: "Services" = Depends(graph)
    ) -> PublishedProfile:
        if stats is not None:
            stats["profile_lookup"] += 1
        key = data.account_id if isinstance(data, ByAccount) else data.username
        return await services.accounts.published(key)

    @api.post("/export")
    async def export(data: Export, services: "Services" = Depends(graph)) -> list[PublishedProfile]:
        if stats is not None:
            stats["profile_export"] += 1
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


def record(event: transport.Event) -> Record:
    try:
        return Record(account_id=event.key, **event.payload)
    except (ValidationError, TypeError):
        raise dead_letters.InvalidRecord("Invalid public profile payload") from None
