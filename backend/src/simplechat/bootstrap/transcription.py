"""The transcript belongs to Chat. No file identifier or requester appears on the public API."""

import os
from collections.abc import Callable
from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel, ConfigDict, model_validator

from simplechat.bootstrap.limits import RequestLimits
from simplechat.bootstrap.voice_jobs import VoiceJobs
from simplechat.identity.domain.sessions import Session
from simplechat.shared.errors import AppError

Membership = Annotated[UUID, Header(alias="X-Membership-Id")]


class VoiceTranscription(BaseModel):
    state: Literal["absent", "queued", "running", "ready", "no_speech", "failed"]
    text: str | None = None
    poll_after_ms: int | None = None
    retryable: bool | None = None
    retry_of: UUID | None = None


class TranscriptionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    retry_of: UUID | None = None


def enabled() -> bool:
    return os.getenv("SIMPLECHAT_VOICE_TRANSCRIPTION") == "1"


def check_enabled() -> None:
    if not enabled():
        raise AppError("transcription_not_found", 404)


def check_public(request: Request) -> None:
    if request.method != "GET" or os.getenv("SIMPLECHAT_LOCAL_TRANSCRIPTION") != "1":
        check_enabled()
    if request.query_params or len(request.headers.getlist("x-membership-id")) > 1:
        raise AppError("invalid_request", 422)


def public(
    queue: VoiceJobs,
    actor: Callable[..., object],
    passive: Callable[..., object],
    limits: RequestLimits,
) -> APIRouter:
    router = APIRouter(tags=["messaging"], dependencies=[Depends(check_public)])
    path = "/messages/{message_id}/transcription"

    @router.get(path, response_model_exclude_none=True)
    async def get_transcription(
        message_id: UUID,
        membership_id: Membership,
        session: Session = Depends(passive),
    ) -> VoiceTranscription:
        limits.transcript_reads.charge(session.account_id.bytes)
        result = await queue.status(
            session.account_id, membership_id, message_id, include_result=enabled()
        )
        return VoiceTranscription.model_validate(result)

    @router.post(
        path, response_model_exclude_none=True, responses={202: {"model": VoiceTranscription}}
    )
    async def transcribe(
        message_id: UUID,
        membership_id: Membership,
        body: TranscriptionRequest,
        response: Response,
        account: UUID = Depends(actor),
    ) -> VoiceTranscription:
        limits.transcript_requests.charge(account.bytes)
        result = await queue.request(account, membership_id, message_id, body.retry_of)
        reply = VoiceTranscription.model_validate(result)
        if reply.state in ("queued", "running"):
            response.status_code = 202
        return reply

    return router


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Grant(Claim):
    job_id: UUID
    lease: UUID


class Completion(Grant):
    text: str | None = None
    error: Literal["temporary", "invalid", "deferred"] | None = None

    @model_validator(mode="after")
    def check_result(self) -> Self:
        if (self.error is None) == (self.text is None):
            raise ValueError("Expected text or an error")
        if self.text is not None and ("\x00" in self.text or len(self.text.encode()) > 65536):
            raise ValueError("Invalid transcript")
        return self


def internal(queue: VoiceJobs) -> APIRouter:
    router = APIRouter(prefix="/internal/transcription", dependencies=[Depends(check_enabled)])

    @router.post("/claim", response_model=None)
    async def claim(request: Request, _: Claim) -> dict[str, UUID] | Response:
        return await queue.claim(request.is_disconnected) or Response(status_code=204)

    @router.post("/renew", status_code=204)
    async def renew(grant: Grant) -> None:
        await queue.renew(grant.job_id, grant.lease)

    @router.post("/finish", status_code=204)
    async def finish(completion: Completion) -> None:
        await queue.finish(completion.job_id, completion.lease, completion.text, completion.error)

    @router.post("/resolve")
    async def resolve(grant: Grant) -> dict[str, str | int]:
        audio = await queue.resolve(grant.job_id, grant.lease)
        return {"key": f"objects/{audio.asset}/content", "size": audio.size}

    return router
