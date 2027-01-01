"""Chat's private snapshot endpoints for the Go Inbox service."""

from collections.abc import Callable
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from simplechat.bootstrap import inbox_metrics
from simplechat.bootstrap.services import Services
from simplechat.conversations.application.ports.inbound import ChatSnapshot, ChatSnapshotV2

PATH = "/internal/inbox/snapshot"
PATH_V2 = "/internal/inbox/snapshot-v2"


class SnapshotRequest(BaseModel):
    account_id: UUID
    known: dict[UUID, tuple[UUID, int, int]]


class SnapshotRequestV2(SnapshotRequest):
    previews: set[UUID]


def chat_router(graph: Callable[..., object]) -> APIRouter:
    api = APIRouter()

    @api.post(PATH)
    async def snapshot(
        request: SnapshotRequest, services: Services = Depends(graph)
    ) -> ChatSnapshot:
        with inbox_metrics.stage("snapshot"):
            return await services.conversations.snapshot(request.account_id, request.known)

    @api.post(PATH_V2)
    async def snapshot_v2(
        request: SnapshotRequestV2, services: Services = Depends(graph)
    ) -> ChatSnapshotV2:
        with inbox_metrics.stage("snapshot"):
            return await services.conversations.snapshot_v2(
                request.account_id, request.known, request.previews
            )

    return api
