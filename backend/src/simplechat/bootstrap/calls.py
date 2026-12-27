"""Wire direct calls to Chat, Identity, Notifications and Realtime."""

import asyncio
import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Header, Request, WebSocket
from pydantic import BaseModel, ConfigDict, Field
from redis.exceptions import RedisError
from sqlalchemy import text

from simplechat.bootstrap import directory, transport
from simplechat.bootstrap.limits import BucketSet
from simplechat.identity.api.http import sessions
from simplechat.identity.domain.sessions import Session
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError
from simplechat.sync.infrastructure.calls import CallStore, Endpoint, Media, Room
from simplechat.sync.infrastructure.signaling import SignalConnection


class Participants(BaseModel):
    recipient: UUID
    caller_name: str
    recipient_name: str
    muted: bool


def chat_router(database: transport.Database) -> APIRouter:
    router = APIRouter()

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
        return Participants.model_validate(row)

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


class CallEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    endpoint_id: UUID = Field(repr=False)


class CallCommand(CallEndpoint):
    request_id: UUID


class CreateCall(CallCommand):
    chat_id: UUID
    membership_id: UUID
    requested_media: Media = "audio"


class CallView(BaseModel):
    call_id: UUID
    chat_id: UUID
    direction: Literal["incoming", "outgoing"]
    state: Literal["ringing", "accepted"]
    selected: bool
    muted: bool
    expires_at: datetime
    peer_name: str
    requested_media: Media
    answered_media: Media


class CallSnapshot(BaseModel):
    enabled: bool
    call: CallView | None


class WebPushClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: UUID
    call_id: UUID
    session_id: UUID
    binding_id: UUID
    detailed: bool = Field(strict=True)
    retry_token: UUID | None = Field(default=None, repr=False)


class WebPushGrant(BaseModel):
    job_id: UUID
    retry_token: UUID = Field(repr=False)
    caller_name: str | None = Field(repr=False)
    expires_at: datetime
    requested_media: Media


class IceServer(BaseModel):
    urls: list[str]
    username: str | None = None
    credential: str | None = Field(default=None, repr=False)


class CallTicket(BaseModel):
    ticket: str = Field(repr=False)
    ice_servers: list[IceServer]
    relay_only: bool
    video_enabled: bool


def _pilot_accounts(name: str) -> frozenset[UUID]:
    return frozenset(UUID(a.strip()) for a in os.getenv(name, "").split(",") if a.strip())


@dataclass(frozen=True)
class CallConfig:
    enabled: bool = False
    accounts: frozenset[UUID] = frozenset()
    urls: tuple[str, ...] = ()
    secret: str = field(default="", repr=False)
    relay_only: bool = False
    video: bool = False
    video_accounts: frozenset[UUID] = frozenset()
    media_v2: bool = False
    web_call_push: bool = False

    @classmethod
    def load(cls) -> "CallConfig":
        if os.getenv("SIMPLECHAT_CALLS") != "1":
            return cls()
        try:
            return cls._enabled()
        except ValueError:
            # Keep chat subscriptions available, but never downgrade a bad
            # relay policy to direct ICE or an invalid pilot list to everyone.
            logging.getLogger(__name__).error("Calls disabled: invalid call or TURN configuration")
            return cls()

    @classmethod
    def _enabled(cls) -> "CallConfig":
        accounts = _pilot_accounts("SIMPLECHAT_CALLS_ACCOUNTS")
        try:
            video_accounts = _pilot_accounts("SIMPLECHAT_VIDEO_CALLS_ACCOUNTS")
            video = os.getenv("SIMPLECHAT_VIDEO_CALLS") == "1"
        except ValueError:
            logging.getLogger(__name__).error("Video disabled: invalid video pilot list")
            video_accounts = frozenset()
            video = False
        urls = tuple(
            u.strip() for u in os.getenv("SIMPLECHAT_TURN_URLS", "").split(",") if u.strip()
        )
        secret = os.getenv("SIMPLECHAT_TURN_SECRET", "")
        relay = os.getenv("SIMPLECHAT_TURN_RELAY_ONLY", "")
        if relay not in ("", "0", "1"):
            raise ValueError("Invalid SIMPLECHAT_TURN_RELAY_ONLY")
        for url in urls:
            match = re.fullmatch(
                r"(?:stun|turn|turns):(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])"
                r"(?::([0-9]{1,5}))?(?:\?transport=(?:udp|tcp))?",
                url,
            )
            if not match or not 1 <= int(match.group(1) or "3478") <= 65535:
                raise ValueError("Invalid SIMPLECHAT_TURN_URLS")
        turn = any(u.startswith("turn") for u in urls)
        if (relay == "1" and not turn) or (turn and (len(secret) < 32 or not secret.isascii())):
            raise ValueError("TURN requires URLs and SIMPLECHAT_TURN_SECRET")
        return cls(
            enabled=True,
            accounts=accounts,
            urls=urls,
            secret=secret,
            relay_only=relay == "1",
            video=video,
            video_accounts=video_accounts,
            media_v2=video and os.getenv("SIMPLECHAT_CALL_MEDIA_V2") == "1",
            web_call_push=os.getenv("SIMPLECHAT_WEB_CALL_PUSH") == "1",
        )

    def supports(self, uid: UUID) -> bool:
        return self.enabled and (not self.accounts or uid in self.accounts)

    def supports_video(self, uid: UUID) -> bool:
        return (
            self.video
            and self.supports(uid)
            and (not self.video_accounts or uid in self.video_accounts)
        )

    def video_pair(self, caller: UUID, recipient: UUID) -> bool:
        return self.supports_video(caller) and self.supports_video(recipient)

    def supports_media_v2(self, room: Room) -> bool:
        return (
            self.media_v2
            and room.video_enabled
            and self.video_pair(room.caller.account, room.recipient)
        )

    def ice_servers(self) -> list[IceServer]:
        servers = []
        stun = [u for u in self.urls if u.startswith("stun:")]
        if stun and not self.relay_only:
            servers.append(IceServer(urls=stun))
        turn = [u for u in self.urls if u.startswith("turn")]
        if turn:
            # coturn TURN REST ephemeral password. No account or call ids.
            name = f"{int(time()) + 3600}:{secrets.token_urlsafe(16)}"
            password = base64.b64encode(
                hmac.digest(self.secret.encode(), name.encode(), hashlib.sha1)
            ).decode()
            servers.append(IceServer(urls=turn, username=name, credential=password))
        return servers


@dataclass(frozen=True)
class Actor:
    account: UUID
    session: UUID
    web: bool
    limited: bool = False

    def endpoint(self, eid: UUID) -> Endpoint:
        return Endpoint.bind(self.account, self.session, self.web, eid)


async def peers(chat: UUID, caller: UUID, membership: UUID) -> Participants:
    data = await transport.post(
        "chat",
        "/internal/calls/peers",
        {"chat_id": chat, "account_id": caller, "membership_id": membership},
    )
    return Participants.model_validate(data)


class Calls:
    def __init__(self, store: CallStore, config: CallConfig) -> None:
        self.store = store
        self.config = config
        self.pending: set[asyncio.Task[None]] = set()
        self.tickets = BucketSet(30, time)

    async def close(self) -> None:
        for task in self.pending:
            task.cancel()
        await asyncio.gather(*self.pending, return_exceptions=True)

    async def check(self, room: Room) -> Participants:
        try:
            if not room.callee and await self.store.redis.exists(self.store.drain_key):
                raise AppError("call_unavailable", 403)
            pair = await peers(room.chat, room.caller.account, room.membership)
            bindings = {room.caller.session: room.caller.account}
            if room.callee:
                bindings[room.callee.session] = room.recipient
            if (
                pair.recipient != room.recipient
                or not all(self.config.supports(uid) for uid in bindings.values())
                or await transport.post(
                    "identity",
                    "/internal/calls/live",
                    {str(k): str(v) for k, v in bindings.items()},
                )
                is not True
            ):
                raise AppError("call_unavailable", 403)
            return pair
        except AppError as error:
            if error.status in (403, 404):
                await self.store.change(room, None, "revoked")
            raise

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

    async def snapshot(
        self, actor: Actor, endpoint_id: UUID | None, cid: UUID | None = None
    ) -> CallSnapshot:
        empty = CallSnapshot(enabled=self.config.supports(actor.account), call=None)
        if not empty.enabled:
            return empty
        room = await self.store.current(actor.account)
        if not room or (cid and cid != room.id):
            return empty
        incoming = room.side(actor.account) == "callee"
        selected = bool(endpoint_id and room.selected(actor.endpoint(endpoint_id)))
        if not selected and not (incoming and not room.callee):
            return empty
        try:
            pair = await self.check(room)
        except AppError as exc:
            if exc.status in (403, 404):
                return empty
            raise
        # A foreground JS request for /current can be suspended on lock.
        # Only the native controller's per-call poll confirms presentation.
        if incoming and not room.callee and cid and endpoint_id and actor.limited:
            await self.store.acknowledge(room, actor.session)
        if await self.store.get(room.id) != room:
            return await self.snapshot(actor, endpoint_id, room.id)
        expiry = room.expires_at
        if room.callee:
            ttl = await self.store.redis.ttl(self.store.keys(room)[0])
            if ttl < 0:
                return empty
            expiry = datetime.fromtimestamp(time() + ttl, UTC)
        return CallSnapshot(
            enabled=True,
            call=CallView(
                call_id=room.id,
                chat_id=room.chat,
                direction="incoming" if incoming else "outgoing",
                state="accepted" if room.callee else "ringing",
                selected=selected,
                requested_media=room.requested_media,
                answered_media=room.answered_media,
                expires_at=expiry,
                muted=incoming and pair.muted,
                peer_name="SimpleChat"
                if actor.limited
                else pair.caller_name
                if incoming
                else pair.recipient_name,
            ),
        )

    async def dial(self, actor: Actor, data: CreateCall, video: bool) -> CallSnapshot:
        if not self.config.supports(actor.account):
            raise AppError("call_unavailable", 403)
        pair = await peers(data.chat_id, actor.account, data.membership_id)
        if not self.config.supports(pair.recipient):
            raise AppError("call_unavailable", 403)
        room, created = await self.store.create(
            actor.endpoint(data.endpoint_id),
            pair.recipient,
            data.chat_id,
            data.membership_id,
            data.request_id,
            caller_video=video and self.config.video_pair(actor.account, pair.recipient),
            requested_media=data.requested_media,
        )
        if created and not pair.muted:
            self.dispatch(room)
        return await self.snapshot(actor, data.endpoint_id, room.id)

    async def action(
        self,
        actor: Actor,
        cid: UUID,
        command: CallCommand,
        verb: str,
        *,
        video: bool = False,
        answer_video: bool = False,
    ) -> CallSnapshot:
        room = await self.store.get(cid)
        if room:
            side = room.side(actor.account)
            endpoint = actor.endpoint(command.endpoint_id)
            if verb == "accept":
                await self.check(room)
                await self.store.accept(
                    room,
                    endpoint,
                    callee_video=video
                    and self.config.video_pair(room.caller.account, room.recipient),
                    answer_video=answer_video,
                )
            else:
                if verb == "decline":
                    if side != "callee" or room.callee:
                        raise AppError("call_gone", 409)
                elif not room.selected(endpoint):
                    raise AppError("call_unavailable", 403)
                if not await self.store.change(room, None, verb):
                    # Only the initiator can still cancel a call that raced acceptance.
                    latest = await self.store.get(cid)
                    if latest and verb == "end" and latest.selected(endpoint):
                        await self.store.change(latest, None, verb)
                    elif latest:
                        raise AppError("call_gone", 409)
        elif verb == "accept":
            raise AppError("call_gone", 409)
        return await self.snapshot(actor, command.endpoint_id, cid)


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
    api = APIRouter(prefix="/calls", tags=["calls"])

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

    @api.get("/current")
    async def current_call(
        actor: Actor = Depends(normal), x_call_endpoint: UUID | None = Header(None)
    ) -> CallSnapshot:
        return await calls.snapshot(actor, x_call_endpoint)

    @api.get("/{call_id}")
    async def call_state(
        call_id: UUID,
        actor: Actor = Depends(participant),
        x_call_endpoint: UUID | None = Header(None),
    ) -> CallSnapshot:
        return await calls.snapshot(actor, x_call_endpoint, call_id)

    @api.post("/{call_id}/presented", status_code=204)
    async def presented(
        call_id: UUID,
        request: Request,
        x_call_endpoint: UUID = Header(),
        session: Session = Depends(passive or current),
    ) -> None:
        if session.client != "web" or not calls.config.web_call_push:
            raise AppError("forbidden", 403)
        if len(request.headers.getlist("x-call-endpoint")) != 1:
            raise AppError("invalid_request", 400)
        # The endpoint identifies the rendering tab. Only the authenticated
        # web session determines which browser's notification can be suppressed.
        room = await calls.store.get(call_id)
        if (
            not room
            or room.recipient != session.account_id
            or room.callee
            or not calls.config.supports(session.account_id)
        ):
            raise AppError("call_gone", 409)
        await calls.check(room)
        if not await calls.store.web_presented(room, session.session_id):
            raise AppError("call_gone", 409)

    @api.post("")
    async def place_call(
        data: CreateCall,
        actor: Actor = Depends(normal),
        x_call_video: Literal["1"] | None = Header(None),
    ) -> CallSnapshot:
        return await calls.dial(actor, data, x_call_video == "1")

    @api.post("/{call_id}/accept")
    async def accept_call(
        call_id: UUID,
        data: CallCommand,
        actor: Actor = Depends(participant),
        x_call_video: Literal["1"] | None = Header(None),
        x_call_answer: Literal["video"] | None = Header(None),
    ) -> CallSnapshot:
        return await calls.action(
            actor,
            call_id,
            data,
            "accept",
            video=x_call_video == "1",
            answer_video=x_call_answer == "video",
        )

    @api.post("/{call_id}/decline")
    async def decline_call(
        call_id: UUID, data: CallCommand, actor: Actor = Depends(participant)
    ) -> CallSnapshot:
        return await calls.action(actor, call_id, data, "decline")

    @api.post("/{call_id}/end")
    async def end_call(
        call_id: UUID, data: CallCommand, actor: Actor = Depends(participant)
    ) -> CallSnapshot:
        return await calls.action(actor, call_id, data, "end")

    @api.post("/{call_id}/ticket", response_model_exclude_none=True)
    async def call_ticket(
        call_id: UUID, data: CallEndpoint, actor: Actor = Depends(participant)
    ) -> CallTicket:
        calls.tickets.charge(actor.account.bytes)
        room = await calls.store.get(call_id)
        if not room or not room.callee or not room.selected(actor.endpoint(data.endpoint_id)):
            raise AppError("call_gone", 409)
        await calls.check(room)
        ticket = await calls.store.issue(room, room.side(actor.account))
        return CallTicket(
            ticket=ticket,
            ice_servers=calls.config.ice_servers(),
            relay_only=calls.config.relay_only,
            video_enabled=room.video_enabled,
        )

    @api.websocket("/signal")
    async def signal(socket: WebSocket) -> None:
        await SignalConnection(
            socket, calls.store, calls.check, lambda room: calls.config.supports_media_v2(room)
        ).serve(web_origin)

    return api
