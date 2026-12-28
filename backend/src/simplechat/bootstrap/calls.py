"""Compose the Calls application with Identity, Chat and Notifications RPCs."""

import asyncio
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from time import time
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import TypeAdapter
from redis.exceptions import RedisError

from simplechat.bootstrap import directory, transport
from simplechat.bootstrap.limits import BucketSet
from simplechat.calls.api import http
from simplechat.calls.api.models import CallTicket, WebPushClaim, WebPushGrant
from simplechat.calls.application import Lifecycle
from simplechat.calls.application.ports import Reservations
from simplechat.calls.domain import Actor, Participants, Room
from simplechat.calls.infrastructure.config import CallConfig
from simplechat.identity.api.http import sessions
from simplechat.identity.domain.sessions import Session
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError

_participants = TypeAdapter(Participants)


async def live(bindings: dict[UUID, UUID]) -> bool:
    return (
        await transport.post(
            "identity",
            "/internal/calls/live",
            {str(k): str(v) for k, v in bindings.items()},
        )
        is True
    )


async def peers(chat: UUID, caller: UUID, membership: UUID) -> Participants:
    data = await transport.post(
        "chat",
        "/internal/calls/peers",
        {"chat_id": chat, "account_id": caller, "membership_id": membership},
    )
    return _participants.validate_python(data)


class Calls(Lifecycle[CallConfig]):
    def __init__(self, store: Reservations, config: CallConfig) -> None:
        super().__init__(store, config, peers, live)
        self.pending: set[asyncio.Task[None]] = set()
        self.tickets = BucketSet(30, time)

    async def close(self) -> None:
        for task in self.pending:
            task.cancel()
        await asyncio.gather(*self.pending, return_exceptions=True)

    async def invite(self, room: Room) -> None:
        try:
            # Acknowledge per iOS session, not per account. A desktop browser
            # or a second phone must never suppress this phone's incoming call.
            await asyncio.sleep(1)
            if await self.store.get(room.id) != room or (await self.check(room)).muted:
                return
            seen = await self.store.acknowledged(room)
            if await self.store.get(room.id) == room and room.expires_at > datetime.now(UTC):
                await transport.post(
                    "notifications",
                    "/internal/voip/ring",
                    {
                        "account_id": room.recipient,
                        "call_id": room.id,
                        "expires_at": room.expires_at,
                        "exclude_sessions": seen,
                        **({"requested_media": "video"} if room.requested_media == "video" else {}),
                    },
                )
        except (AppError, RedisError, TimeoutError, OSError) as exc:
            telemetry.failure("calls.invite", exc)

    async def _web_ring(self, cid: UUID, recipient: UUID) -> tuple[Room, Participants] | None:
        if not self.config.web_call_push or not self.config.supports(recipient):
            return None
        room = await self.store.get(cid)
        if not room or room.callee or room.recipient != recipient:
            return None
        if room.expires_at <= datetime.now(UTC) + timedelta(seconds=1):
            telemetry.metrics.calls.add(1, {"event": "web_skip_expired"})
            return None
        pair = await self.check(room)
        if pair.muted:
            telemetry.metrics.calls.add(1, {"event": "web_skip_muted"})
            return None
        return room, pair

    async def invite_web(self, room: Room) -> None:
        # A separate task lets PushKit proceed even when the Web RPC stalls.
        try:
            due = room.started + timedelta(seconds=1)
            await asyncio.sleep(max(0.0, (due - datetime.now(UTC)).total_seconds()))
            async with asyncio.timeout(3):
                if not await self._web_ring(room.id, room.recipient):
                    return
                if await self.store.get(room.id) != room:
                    return
                await transport.post(
                    "notifications",
                    "/internal/web-push/ring",
                    {
                        "account_id": room.recipient,
                        "call_id": room.id,
                        "started_at": room.started,
                        "expires_at": room.expires_at,
                        "requested_media": room.requested_media,
                    },
                )
        except (AppError, RedisError, TimeoutError, OSError, ValueError) as exc:
            telemetry.failure("calls.web_invite", exc)

    def dispatch(self, room: Room) -> None:
        for invite in (
            (self.invite, self.invite_web) if self.config.web_call_push else (self.invite,)
        ):
            task = asyncio.create_task(invite(room))
            self.pending.add(task)
            task.add_done_callback(self.pending.discard)

    async def claim_web_push(self, data: WebPushClaim) -> WebPushGrant | None:
        try:
            active = await self._web_ring(data.call_id, data.account_id)
        except AppError as error:
            if error.status in (403, 404):
                return None
            raise
        if not active:
            return None
        room, pair = active
        # A bad or just-revoked receiving session must not cancel the invitation
        # for the account's other devices.
        if (
            await transport.post(
                "identity",
                "/internal/push/session",
                {"account_id": room.recipient, "session_id": data.session_id, "client": "web"},
            )
            is not True
        ):
            telemetry.metrics.calls.add(1, {"event": "web_skip_session"})
            return None
        claim = await self.store.claim_web_ring(
            room, data.session_id, data.binding_id, data.retry_token
        )
        if claim is None:
            return None
        job_id, token = claim
        return WebPushGrant(
            job_id=job_id,
            retry_token=token,
            caller_name=pair.caller_name if data.detailed else None,
            expires_at=room.expires_at,
            requested_media=room.requested_media,
        )


def web_push_router(calls: Calls) -> APIRouter:
    api = APIRouter()

    @api.post("/internal/calls/web-push-claim")
    async def claim(data: WebPushClaim) -> WebPushGrant | None:
        return await calls.claim_web_push(data)

    return api


def router(
    calls: Calls,
    current: Callable[..., object],
    web_origin: str,
    passive: Callable[..., object] | None = None,
) -> APIRouter:

    async def normal(session: Session = Depends(current)) -> Actor:
        return Actor(session.account_id, session.session_id, session.client == "web")

    async def participant(
        request: Request, client: sessions.ClientHeader, expected_id: sessions.SessionHeader = None
    ) -> Actor:
        # Limited iOS credentials are accepted only on routes scoped to a
        # specific call. Do not feed them into general session resolution.
        auth = request.headers.get("authorization", "")
        sessions._check_transport(request, web_origin, client)
        if client == "ios" and auth.startswith("Call "):
            if len(request.headers.getlist("authorization")) != 1:
                raise AppError("forbidden", 403)
            sid, _, secret = auth[5:].partition(":")
            if not re.fullmatch(r"[a-f0-9]{64}", secret):
                raise AppError("forbidden", 403)
            try:
                owner = UUID(sid)
            except ValueError:
                raise AppError("forbidden", 403) from None
            if expected_id and owner != expected_id:
                raise AppError("forbidden", 403)
            data = await transport.post(
                "notifications",
                "/internal/voip/verify",
                {"session_id": owner, "device_secret": secret},
            )
            if UUID(data["session_id"]) != owner:
                raise AppError("forbidden", 403)
            return Actor(UUID(data["account_id"]), owner, False, True)
        if not expected_id or len(request.headers.getlist("x-session-id")) != 1:
            raise AppError("session_id_required", 400)
        session = await directory.RemoteSessions().resolve(
            sessions._access(request, client), client, expected_id=expected_id
        )
        return Actor(session.account_id, session.session_id, client == "web")

    async def observer(session: Session = Depends(passive or current)) -> Actor:
        return Actor(session.account_id, session.session_id, session.client == "web")

    async def ticket(actor: Actor, cid: UUID, endpoint: UUID) -> CallTicket:
        calls.tickets.charge(actor.account.bytes)
        token, video = await calls.ticket(actor, cid, endpoint)
        return CallTicket(
            ticket=token,
            ice_servers=calls.config.ice_servers(),
            relay_only=calls.config.relay_only,
            video_enabled=video,
        )

    return http.router(calls, web_origin, normal, participant, observer, ticket)
