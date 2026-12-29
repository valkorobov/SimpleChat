"""Call reservations and private signaling, coordinated atomically in Redis."""

import hashlib
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from opentelemetry.trace import SpanKind
from pydantic import TypeAdapter
from redis.asyncio import Redis

from simplechat.calls.domain import LEASE, RING, Endpoint, Media, Room, Side
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError

_rooms = TypeAdapter(Room)


def serialized(room: Room) -> str:
    # _CHANGE and _SIGNAL compare the entire JSON byte for byte. Audio-only
    # rooms predate the video fields and include explicit nulls.
    exclude = (
        None
        if room.caller_video
        else {"caller_video", "requested_media", "video_enabled", "answered_media"}
    )
    return _rooms.dump_json(room, exclude=exclude).decode()


# Room and the two busy markers always expire together. Replaying a create after
# hangup must not ring again. Quotas are shared by all Calls processes.
_CREATE = """
local prior = redis.call('GET', KEYS[4])
if prior then return prior end
if redis.call('EXISTS', KEYS[6]) > 0 then return 'draining' end
if redis.call('EXISTS', KEYS[2], KEYS[3], KEYS[7], KEYS[8]) > 0 then return 'busy' end
local count = redis.call('INCR', KEYS[5])
if count == 1 then redis.call('EXPIRE', KEYS[5], 60) end
if count > 10 then return 'limited' end
redis.call('SET', KEYS[4], ARGV[1], 'EX', 300)
redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
for i=2,3 do redis.call('SET', KEYS[i], ARGV[1], 'EX', ARGV[3]) end
return ARGV[1]
"""

# Compare the entire immutable version read before authorization. A late
# decline cannot end an already accepted call, even on the same account.
_CHANGE = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
for i=2,3 do
    if redis.call('GET', KEYS[i]) ~= ARGV[2] then return 0 end
end
if ARGV[3] == '' then
    redis.call('DEL', KEYS[1], KEYS[2], KEYS[3], KEYS[4])
    redis.call('PUBLISH', KEYS[4], '{"type":"ended"}')
else
    if redis.call('EXISTS', KEYS[5]) > 0 then return 0 end
    redis.call('SET', KEYS[1], ARGV[3], 'EX', ARGV[4])
    for i=2,3 do redis.call('EXPIRE', KEYS[i], ARGV[4]) end
end
return 1
"""

# A web acknowledgement belongs to one session, even if several tabs render
# the call. Keep these records separate from PushKit's per-device ACKs. Never
# extend a reservation past the original ringing deadline, even on a retry.
_WEB_RINGING = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] or redis.call('EXISTS', KEYS[4]) > 0 then
    return 'gone'
end
for i=2,3 do
    if redis.call('GET', KEYS[i]) ~= ARGV[4] then return 'gone' end
end
local now = redis.call('TIME')
local ms = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
local ttl = math.min(redis.call('PTTL', KEYS[1]), tonumber(ARGV[2]) - ms)
if ttl <= 0 then return 'gone' end
"""

_WEB_PRESENTED = (
    _WEB_RINGING
    + """
local added = redis.call('SADD', KEYS[5], ARGV[3])
redis.call('PEXPIRE', KEYS[5], ttl)
if added == 1 then return 'presented' end
return 'duplicate'
"""
)

# Only the successful claimant receives the retry token. Consume it once,
# retaining the original job id as a fence against later first attempts.
_WEB_CLAIM = (
    _WEB_RINGING
    + """
if ttl < 1000 then return 'expired' end
if redis.call('SISMEMBER', KEYS[5], ARGV[3]) == 1 then return 'presented' end
local reservation = KEYS[6]
if ARGV[5] == '' then
    if redis.call('EXISTS', reservation) > 0 then return 'duplicate' end
    redis.call('HSET', reservation, 'owner', ARGV[3], 'retry', ARGV[6], 'job', ARGV[7])
    redis.call('PEXPIRE', reservation, ttl)
    return ARGV[7]
end
if redis.call('HGET', reservation, 'owner') ~= ARGV[3]
    or redis.call('HGET', reservation, 'retry') ~= ARGV[5] then return 'duplicate' end
redis.call('HDEL', reservation, 'retry')
return redis.call('HGET', reservation, 'job')
"""
)

# The socket id fences late frames from a previous connection. Relay payloads
# are only PUBLISHed. Bind v2 to the exact socket so replacing it on a
# previous release of Realtime cannot inherit its capability.
_SIGNAL = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return -1 end
local k,op,me,peer,socket = KEYS[4],ARGV[2],ARGV[3],ARGV[4],ARGV[5]
local gen = tonumber(redis.call('HGET', k, 'generation') or '0')
local now = tonumber(redis.call('TIME')[1])
if op == 'join' then
    redis.call('HSET', k, me, socket, me..':v2', ARGV[9] == '1' and socket or '')
    redis.call('EXPIRE', k, ARGV[6])
elseif redis.call('HGET', k, me) ~= socket then return -2
elseif op == 'leave' then
    redis.call('HDEL', k, me, me..':v2')
    local recipient = redis.call('HGET', k, peer)
    if recipient and tonumber(redis.call('HGET', k, 'v2:generation')) == gen then
        local n = redis.call('HINCRBY', k, me..':seq', 1)
        redis.call('PUBLISH', k, cjson.encode({to=peer,seq=n,socket=recipient,peer_left=gen}))
    end
    return 0
end
if op == 'pulse' or op == 'join' then
    redis.call('HSET', k, me..':at', now)
    local last = redis.call('HGET', k, peer..':at')
    if not last or not redis.call('HGET', k, peer) then return 0 end
    local ttl = tonumber(ARGV[6]) - (now - tonumber(last))
    if ttl <= 0 then return 0 end
    for i=1,4 do redis.call('EXPIRE', KEYS[i], ttl) end
    if op == 'pulse' then return gen end
elseif tonumber(ARGV[7]) ~= gen or gen == 0 then return 0
elseif op == 'frame' then
    local n = redis.call('HINCRBY', k, me..':seq', 1)
    redis.call('PUBLISH', k, cjson.encode({to=peer,seq=n,body=ARGV[8]}))
    return gen
elseif op == 'restart' and ARGV[9] ~= '1' then
    redis.call('HDEL', k, me..':v2')
end
gen = redis.call('HINCRBY', k, 'generation', 1)
redis.call('HSET', k, 'caller:seq', 0, 'callee:seq', 0)
local start = {type='start',generation=gen,
    caller=redis.call('HGET', k, 'caller'),callee=redis.call('HGET', k, 'callee')}
if ARGV[9] == '1' and start.caller and start.callee
    and redis.call('HGET', k, 'caller:v2') == start.caller
    and redis.call('HGET', k, 'callee:v2') == start.callee then
    start.media_version = 2
    redis.call('HSET', k, 'v2:generation', gen)
else
    redis.call('HDEL', k, 'v2:generation')
end
redis.call('PUBLISH', k, cjson.encode(start))
return gen
"""


@dataclass
class CallStore:
    redis: Redis
    channel: str
    subscriptions: Redis | None = None

    @property
    def prefix(self) -> str:
        return self.channel + ":{calls}:"

    @property
    def drain_key(self) -> str:
        return self.prefix + "drain"

    def keys(self, room: Room) -> tuple[str, str, str, str]:
        base = self.prefix
        return (
            f"{base}room:{room.id}",
            f"{base}busy:{room.caller.account}",
            f"{base}busy:{room.recipient}",
            f"{base}signal:{room.id}",
        )

    async def current(self, account: UUID) -> Room | None:
        cid = await self.redis.get(f"{self.prefix}busy:{account}")
        return await self.get(UUID(str(cid))) if cid else None

    async def get(self, cid: UUID) -> Room | None:
        raw = await self.redis.get(f"{self.prefix}room:{cid}")
        return _rooms.validate_json(raw) if raw else None

    async def notify(self, room: Room, event: str) -> None:
        telemetry.metrics.calls.add(1, {"event": event})
        for uid in (room.caller.account, room.recipient):
            with telemetry.span("redis.publish", SpanKind.PRODUCER):
                payload = f"call:{uid}"
                parent = telemetry.parent()
                await self.redis.publish(self.channel, f"{payload}|{parent}" if parent else payload)

    async def draining(self) -> bool:
        return bool(await self.redis.exists(self.drain_key))

    async def ttl(self, room: Room) -> int:
        return int(await self.redis.ttl(self.keys(room)[0]))

    @asynccontextmanager
    async def listen(self, room: Room) -> AsyncIterator[AsyncIterator[str]]:
        # Subscribe before joining, so the first frame cannot race the subscription.
        client = self.subscriptions if self.subscriptions is not None else self.redis
        async with client.pubsub() as bus:
            await bus.subscribe(self.keys(room)[3])
            ack = await bus.get_message(timeout=2)
            if not ack or ack["type"] != "subscribe":
                raise TimeoutError

            async def messages() -> AsyncIterator[str]:
                while True:
                    message = await bus.get_message(timeout=5)
                    if message is None:
                        await bus.ping()
                        message = await bus.get_message(timeout=3)
                        if not message:
                            raise TimeoutError
                    if message["type"] == "pong":
                        continue
                    if message["type"] != "message":
                        # Resubscribe implies a possible gap. Force a new negotiation.
                        raise TimeoutError
                    yield message["data"]

            yield messages()

    async def create(
        self,
        endpoint: Endpoint,
        recipient: UUID,
        chat: UUID,
        membership: UUID,
        request: UUID,
        *,
        caller_video: bool = False,
        requested_media: Media = "audio",
    ) -> tuple[Room, bool]:
        if requested_media == "video" and not caller_video:
            raise AppError("call_unavailable", 403)
        now = datetime.now(UTC)
        room = Room(
            id=uuid4(),
            caller=endpoint,
            recipient=recipient,
            chat=chat,
            membership=membership,
            started=now,
            expires_at=now + timedelta(seconds=RING),
            caller_video=caller_video,
            requested_media=requested_media,
        )
        cid = await self.redis.eval(
            _CREATE,
            8,
            *self.keys(room)[:3],
            f"{self.prefix}request:{endpoint.account}:{request}",
            f"{self.prefix}limit:{endpoint.account}",
            self.drain_key,
            f"{self.prefix}group:busy:{endpoint.account}",
            f"{self.prefix}group:busy:{recipient}",
            str(room.id),
            serialized(room),
            RING,
        )
        if cid == "draining":
            raise AppError("call_unavailable", 403)
        if cid == "busy":
            raise AppError("call_busy", 409)
        if cid == "limited":
            raise AppError("rate_limited", 429)
        if cid != str(room.id):
            prior = await self.get(UUID(str(cid)))
            if (
                not prior
                or prior.caller != endpoint
                or prior.chat != chat
                or prior.membership != membership
                or prior.requested_media != requested_media
            ):
                raise AppError("call_gone", 409)
            return prior, False
        await self.notify(room, "created")
        return room, True

    async def change(self, room: Room, replacement: Room | None, reason: str) -> bool:
        changed = await self.redis.eval(
            _CHANGE,
            5,
            *self.keys(room),
            self.drain_key,
            serialized(room),
            str(room.id),
            serialized(replacement) if replacement else "",
            LEASE,
        )
        if changed:
            await self.notify(room, reason)
        return bool(changed)

    async def accept(
        self,
        room: Room,
        endpoint: Endpoint,
        *,
        callee_video: bool = False,
        answer_video: bool = False,
    ) -> Room:
        updated = room.answered(endpoint, datetime.now(UTC), callee_video, answer_video)
        if updated is not room and await self.change(room, updated, "accepted"):
            return updated
        latest = await self.get(room.id)
        if not latest or latest.callee != endpoint:
            raise AppError("call_gone", 409)
        return latest

    async def acknowledge(self, room: Room, sid: UUID) -> None:
        key = f"{self.prefix}ack:{room.id}"
        async with self.redis.pipeline() as pipe:
            await pipe.sadd(key, str(sid))
            await pipe.expire(key, RING)
            await pipe.execute()

    async def acknowledged(self, room: Room) -> list[UUID]:
        return [UUID(str(s)) for s in await self.redis.smembers(f"{self.prefix}ack:{room.id}")]

    def _web_keys(self, room: Room) -> tuple[str, ...]:
        return *self.keys(room)[:3], self.drain_key, f"{self.prefix}web-ack:{room.id}"

    async def web_presented(self, room: Room, sid: UUID) -> bool:
        if room.callee:
            return False
        result = await self.redis.eval(
            _WEB_PRESENTED,
            5,
            *self._web_keys(room),
            serialized(room),
            int(room.expires_at.timestamp() * 1000),
            str(sid),
            str(room.id),
        )
        if result == "presented":
            telemetry.metrics.calls.add(1, {"event": "web_presented"})
        return result in ("presented", "duplicate")

    async def claim_web_ring(
        self, room: Room, sid: UUID, binding: UUID, retry_token: UUID | None = None
    ) -> tuple[UUID, UUID] | None:
        if room.callee:
            return None
        token = retry_token or uuid4()
        result = await self.redis.eval(
            _WEB_CLAIM,
            6,
            *self._web_keys(room),
            f"{self.prefix}web-ring:{room.id}:{binding}",
            serialized(room),
            int(room.expires_at.timestamp() * 1000),
            str(sid),
            str(room.id),
            str(retry_token) if retry_token else "",
            str(token),
            str(uuid4()),
        )
        if result in ("gone", "expired", "presented", "duplicate"):
            telemetry.metrics.calls.add(1, {"event": "web_skip_" + str(result)})
            return None
        return UUID(str(result)), token

    async def issue(self, room: Room, side: Side) -> str:
        raw = secrets.token_urlsafe(32)
        key = hashlib.sha256(raw.encode()).hexdigest()
        await self.redis.set(f"{self.prefix}ticket:{key}", f"{room.id}:{side}", ex=15)
        return raw

    async def consume(self, ticket: str, web: bool) -> tuple[Room, Side]:
        key = hashlib.sha256(ticket.encode()).hexdigest()
        raw = await self.redis.getdel(f"{self.prefix}ticket:{key}")
        if raw:
            cid, _, side = str(raw).partition(":")
            room = await self.get(UUID(str(cid)))
            if room and room.callee:
                owner = room.caller if side == "caller" else room.callee
                if web == (owner.client == "web"):
                    return room, room.side(owner.account)
        raise AppError("call_gone", 409)

    async def signal(
        self,
        room: Room,
        side: Side,
        socket: str,
        action: str,
        generation: int = 0,
        payload: str = "",
        *,
        media_v2: bool = False,
    ) -> int:
        return int(
            await self.redis.eval(
                _SIGNAL,
                4,
                *self.keys(room),
                serialized(room),
                action,
                side,
                "callee" if side == "caller" else "caller",
                socket,
                LEASE,
                generation,
                payload,
                int(media_v2 and room.video_enabled),
            )
        )
