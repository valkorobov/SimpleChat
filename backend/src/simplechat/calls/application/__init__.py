"""Call lifecycle shared by Web, iOS and the invitation workers."""

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from time import time
from typing import Literal
from uuid import UUID

from simplechat.calls.application.ports import DialRequest, Policy, Reservations
from simplechat.calls.domain import Actor, Media, Participants, Room
from simplechat.shared.errors import AppError


@dataclass(frozen=True)
class CallView:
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


@dataclass(frozen=True)
class CallSnapshot:
    enabled: bool
    call: CallView | None


class Lifecycle[P: Policy](ABC):
    def __init__(
        self,
        store: Reservations,
        config: P,
        peers: Callable[[UUID, UUID, UUID], Awaitable[Participants]],
        live: Callable[[dict[UUID, UUID]], Awaitable[bool]],
    ) -> None:
        self.store = store
        self.config = config
        self.peers = peers
        self.live = live

    @abstractmethod
    def dispatch(self, room: Room) -> None: ...

    async def check(self, room: Room) -> Participants:
        try:
            if not room.callee and await self.store.draining():
                raise AppError("call_unavailable", 403)
            pair = await self.peers(room.chat, room.caller.account, room.membership)
            bindings = {room.caller.session: room.caller.account}
            if room.callee:
                bindings[room.callee.session] = room.recipient
            if (
                pair.recipient != room.recipient
                or not all(self.config.supports(uid) for uid in bindings.values())
                or not await self.live(bindings)
            ):
                raise AppError("call_unavailable", 403)
            return pair
        except AppError as error:
            if error.status in (403, 404):
                await self.store.change(room, None, "revoked")
            raise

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
            ttl = await self.store.ttl(room)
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

    async def dial(self, actor: Actor, data: DialRequest, video: bool) -> CallSnapshot:
        if not self.config.supports(actor.account):
            raise AppError("call_unavailable", 403)
        pair = await self.peers(data.chat_id, actor.account, data.membership_id)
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
        endpoint_id: UUID,
        verb: Literal["accept", "decline", "end"],
        *,
        video: bool = False,
        answer_video: bool = False,
    ) -> CallSnapshot:
        room = await self.store.get(cid)
        if room:
            side = room.side(actor.account)
            endpoint = actor.endpoint(endpoint_id)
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
        return await self.snapshot(actor, endpoint_id, cid)

    async def presented(self, actor: Actor, cid: UUID) -> None:
        # A rendering tab may only acknowledge its own browser session.
        room = await self.store.get(cid)
        if (
            not room
            or room.recipient != actor.account
            or room.callee
            or not self.config.supports(actor.account)
        ):
            raise AppError("call_gone", 409)
        await self.check(room)
        if not await self.store.web_presented(room, actor.session):
            raise AppError("call_gone", 409)

    async def ticket(self, actor: Actor, cid: UUID, endpoint_id: UUID) -> tuple[str, bool]:
        room = await self.store.get(cid)
        if not room or not room.callee or not room.selected(actor.endpoint(endpoint_id)):
            raise AppError("call_gone", 409)
        await self.check(room)
        ticket = await self.store.issue(room, room.side(actor.account))
        return ticket, room.video_enabled
