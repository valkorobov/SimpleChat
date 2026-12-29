"""CAS over a bounded room and its account reservations in the Calls Redis slot."""

from time import time
from uuid import UUID

from pydantic import TypeAdapter
from redis.asyncio import Redis
from redis.exceptions import WatchError

from simplechat.calls.domain.groups import DAY, Meeting
from simplechat.shared.errors import AppError

codec = TypeAdapter(Meeting)

# Cache a request's random meeting id, never the secret part of the link.
# A retry after the meeting ends must not restart it.
_CREATE = """
if redis.call("EXISTS", KEYS[4],KEYS[5]) > 0 then return "closed" end
local prior = redis.call("GET", KEYS[6])
if prior then
    if redis.call("EXISTS", ARGV[4] .. prior) == 1 then return prior end
    return "closed"
end
local id = redis.call("GET", KEYS[2])
if id and redis.call("EXISTS", ARGV[4] .. id) == 1 then return id end
redis.call("ZREMRANGEBYSCORE", KEYS[3], "-inf", ARGV[3])
if redis.call("ZCARD", KEYS[3]) >= tonumber(ARGV[5]) then return "full" end
redis.call("SET", KEYS[6], ARGV[2], "EX", ARGV[6])
redis.call("SET", KEYS[1], ARGV[1], "EX", ARGV[6])
redis.call("SET", KEYS[2], ARGV[2], "EX", ARGV[6])
redis.call("ZADD", KEYS[3], ARGV[3]+ARGV[6], ARGV[2])
return ARGV[2]
"""

_LIMIT = """
local n=redis.call("INCR",KEYS[1])
if n==1 then redis.call("EXPIRE",KEYS[1],60) end
return n
"""


class Rooms:
    def __init__(self, redis: Redis, channel: str) -> None:
        self.db = redis
        self.channel = channel
        self.root = channel + ":{calls}:"
        self.prefix = self.root + "group:"
        self.registry = self.prefix + "registry"
        self.rooms = self.prefix + "meeting:"
        self.drains = (self.root + "drain", self.prefix + "drain")

    def index(self, chat: UUID | None, user: UUID) -> str:
        return self.prefix + ("chat:" + str(chat) if chat else "owner:" + str(user))

    async def limit(self, name: str, maximum: int) -> None:
        if int(await self.db.eval(_LIMIT, 1, self.prefix + "rate:" + name)) > maximum:
            raise AppError("room_limited", 429)

    async def create(self, room: Meeting, maximum: int, request: UUID) -> UUID:
        uid = str(room.id)
        result = await self.db.eval(
            _CREATE,
            6,
            self.rooms + uid,
            self.index(room.chat, room.creator),
            self.registry,
            *self.drains,
            self.prefix + f"issued:{room.creator}:{request}",
            codec.dump_json(room),
            uid,
            int(time()),
            self.rooms,
            maximum,
            DAY,
        )
        if result == "closed":
            raise AppError("room_unavailable", 409)
        if result == "full":
            raise AppError("room_limited", 429)
        return UUID(str(result))

    async def get(self, uid: UUID) -> tuple[Meeting, str]:
        value = await self.db.get(self.rooms + str(uid))
        if not value:
            raise AppError("room_unavailable", 404)
        return codec.validate_json(value), str(value)

    async def current(self, chat: UUID | None, account: UUID) -> UUID | None:
        if not chat:
            uid = await self.db.get(self.prefix + "busy:" + str(account))
            if uid:
                return UUID(str(uid))
        uid = await self.db.get(self.index(chat, account))
        return UUID(str(uid)) if uid else None

    async def active(self) -> list[UUID]:
        return [UUID(str(x)) for x in await self.db.zrangebyscore(self.registry, time(), "+inf")]

    async def snapshots(self, rooms: list[UUID]) -> list[Meeting]:
        if not rooms:
            return []
        rows = await self.db.mget([self.rooms + str(uid) for uid in rooms])
        return [codec.validate_json(raw) for raw in rows if raw]

    async def save(
        self, room: Meeting, before: str, admission: bool = False, *, deadline: float | None = None
    ) -> bool:
        old = codec.validate_json(before)
        uid = str(room.id)
        key = self.rooms + uid
        previous_index = self.index(old.chat, old.host)
        index = self.index(room.chat, room.host)
        old_keys = {p.key for p in old.connected() if p.account}
        new_keys = {p.key for p in room.connected() if p.account} if not room.ended else set()
        group = self.prefix + "busy:"
        direct = self.root + "busy:"
        ttl = 120 if room.started else max(1, int(room.created + DAY - time()))
        async with self.db.pipeline(transaction=True) as tx:
            try:
                await tx.watch(
                    key,
                    index,
                    previous_index,
                    *self.drains,
                    *[group + k for k in old_keys | new_keys],
                    *[direct + k for k in new_keys],
                )
                if await tx.get(key) != before:
                    return False
                if admission and await tx.exists(*self.drains):
                    raise AppError("room_unavailable", 409)
                if new_keys and await tx.exists(*[direct + k for k in new_keys]):
                    raise AppError("room_busy", 409)
                # Read every watched reservation in one round trip, including leavers.
                accounts = sorted(old_keys | new_keys)
                values = await tx.mget([group + k for k in accounts]) if accounts else []
                reserved = dict(zip(accounts, values, strict=True))
                if any(reserved[k] not in (None, uid) for k in new_keys):
                    raise AppError("room_busy", 409)
                remove = [group + k for k in old_keys - new_keys if reserved[k] == uid]
                current = await tx.get(index)
                transfer = previous_index != index
                if transfer and (current not in (None, uid) or await tx.get(previous_index) != uid):
                    raise AppError("room_busy", 409)
                # Authorization, SFU health and WATCH reads may outlive an approval.
                if deadline is not None and time() >= deadline:
                    raise AppError("room_conflict", 409)
                room.revision += 1
                tx.multi()  # type: ignore[no-untyped-call]
                if remove:
                    tx.delete(*remove)
                if room.ended:
                    tx.delete(key)
                    if current == uid:
                        tx.delete(index)
                    tx.zrem(self.registry, uid)
                else:
                    tx.set(key, codec.dump_json(room), ex=ttl)
                    tx.zadd(self.registry, {uid: time() + ttl})
                    if transfer:
                        tx.delete(previous_index)
                        tx.set(index, uid, ex=ttl)
                    elif current == uid:
                        tx.expire(index, ttl)
                    for k in new_keys:
                        tx.set(group + k, uid, ex=ttl)
                await tx.execute()
                return True
            except WatchError:
                return False

    async def notify(self, users: set[str]) -> None:
        async with self.db.pipeline(transaction=False) as tx:
            for uid in users:
                tx.publish(self.channel, "room:" + uid)
            await tx.execute()
