"""Short-lived socket leases in Redis, durable last confirmed visits in PostgreSQL."""

from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from typing import cast
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from simplechat.presence.application.use_cases import LEASE
from simplechat.presence.infrastructure.models import PresenceRow

# Each account has a set of sockets scored by last confirmed heartbeat. The
# index stores its newest heartbeat for batched reads and crash detection.
# An account-level TTL alone would let one dead socket outlive the last live
# one. A short-lived close marker outlives every acceptable connect request,
# including a request whose caller timed out before it reached Redis.
_CLOSE = """
redis.call('SET', KEYS[2], '1', 'EX', ARGV[1])
return redis.call('GET', KEYS[1])
"""

_PULSE = """
local index, sockets, owner, closed = KEYS[1], KEYS[2], KEYS[3], KEYS[4]
local op, uid, sid = ARGV[1], ARGV[2], ARGV[3]
local now, cutoff, ttl = ARGV[4], ARGV[5], ARGV[6]
if op ~= 'disconnect' then
    if redis.call('EXISTS', closed) == 1 then return 0 end
    local prior = redis.call('GET', owner)
    if prior and prior ~= uid then return 0 end
    if tonumber(now) + tonumber(ttl) <= tonumber(redis.call('TIME')[1]) then return 0 end
end
redis.call('ZREMRANGEBYSCORE', sockets, '-inf', cutoff)
local first = redis.call('ZCARD', sockets) == 0
if op == 'disconnect' then
    if redis.call('ZREM', sockets, sid) == 0 then return 0 end
    redis.call('DEL', owner)
else
    local previous = redis.call('ZSCORE', sockets, sid)
    if op == 'renew' and not previous then return 0 end
    if previous and tonumber(previous) >= tonumber(now) then return 1 end
    redis.call('ZADD', sockets, now, sid)
    redis.call('EXPIRE', sockets, ttl)
    redis.call('SET', owner, uid, 'EX', ttl)
end
local newest = redis.call('ZREVRANGE', sockets, 0, 0, 'WITHSCORES')
if #newest == 0 then
    redis.call('ZREM', index, uid)
    return 2
end
redis.call('ZADD', index, newest[2], uid)
if first then return 2 end
return 1
"""

_EXPIRE = """
local entry = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, 1)
if #entry == 0 then return nil end
redis.call('ZREM', KEYS[1], entry[1])
return entry[1]
"""


@dataclass(slots=True)
class RedisPresence:
    redis: Redis
    database: async_sessionmaker[AsyncSession]
    prefix: str = "simplechat:{presence}:"

    async def _record(self, accounts: set[UUID], now: datetime) -> None:
        # Never hold a PostgreSQL connection across Redis or authorization calls.
        async with self.database.begin() as session:
            await session.execute(
                insert(PresenceRow)
                .values([{"account_id": uid, "last_seen_at": now} for uid in sorted(accounts)])
                .on_conflict_do_update(
                    index_elements=[PresenceRow.account_id],
                    set_={"last_seen_at": func.greatest(PresenceRow.last_seen_at, now)},
                )
            )

    async def snapshot(self, accounts: set[UUID], cutoff: datetime) -> dict[UUID, datetime | None]:
        result: dict[UUID, datetime | None] = {}
        for batch in batched(accounts, 500, strict=False):
            scores = await self.redis.zmscore(self.prefix + "index", list(map(str, batch)))
            online = {
                uid
                for uid, pulse in zip(batch, scores, strict=True)
                if pulse is not None and float(pulse) > cutoff.timestamp()
            }
            result.update(dict.fromkeys(online))
            if offline := set(batch) - online:
                async with self.database() as session:
                    rows = await session.execute(
                        select(PresenceRow.account_id, PresenceRow.last_seen_at).where(
                            PresenceRow.account_id.in_(offline)
                        )
                    )
                    result.update({uid: last for uid, last in rows})
        return result

    async def _pulse(
        self, op: str, connections: dict[UUID, UUID], now: datetime, cutoff: datetime
    ) -> dict[UUID, int]:
        # 0 = expired, 1 = lease updated, 2 = first connection or last disconnect.
        pulse = self.redis.register_script(_PULSE)
        timing = (now.timestamp(), cutoff.timestamp(), int(LEASE.total_seconds()))
        async with self.redis.pipeline(transaction=False) as pipe:
            for connection, account in connections.items():
                await pulse(
                    keys=[
                        self.prefix + "index",
                        f"{self.prefix}account:{account}",
                        f"{self.prefix}socket:{connection}",
                        f"{self.prefix}closed:{connection}",
                    ],
                    args=(op, str(account), str(connection), *timing),
                    client=pipe,
                )
            return dict(zip(connections, await pipe.execute(), strict=True))

    async def connect(
        self, account: UUID, connection: UUID, now: datetime, cutoff: datetime
    ) -> bool | None:
        changed = await self._pulse("connect", {connection: account}, now, cutoff)
        if not changed[connection]:
            return None
        await self._record({account}, now)
        return changed[connection] == 2

    async def renew(self, connection: UUID, now: datetime, cutoff: datetime) -> bool:
        return connection in await self.renew_many({connection}, now, cutoff)

    async def renew_many(
        self, connections: set[UUID], now: datetime, cutoff: datetime
    ) -> set[UUID]:
        renewed: set[UUID] = set()
        for batch in batched(connections, 500, strict=False):
            keys = [f"{self.prefix}socket:{sid}" for sid in batch]
            owners = await cast(Awaitable[list[str | None]], self.redis.mget(keys))
            found = {sid: UUID(uid) for sid, uid in zip(batch, owners, strict=True) if uid}
            if not found:
                continue
            # A tab can disconnect between MGET and EVAL. Each script rechecks
            # its lease atomically and never writes a new socket on renewal.
            results = await self._pulse("renew", found, now, cutoff)
            live = {sid for sid, status in results.items() if status}
            if live:
                await self._record({found[sid] for sid in live}, now)
                renewed.update(live)
        return renewed

    async def disconnect(
        self, connection: UUID, now: datetime | None, cutoff: datetime
    ) -> UUID | None:
        # Fence any delayed connect before resolving the owner. Renewals check
        # the same marker inside _PULSE, so none can slip past this point.
        owner = await self.redis.eval(
            _CLOSE,
            2,
            f"{self.prefix}socket:{connection}",
            f"{self.prefix}closed:{connection}",
            int(2 * LEASE.total_seconds()),
        )
        if not owner:
            return None
        account = UUID(owner)
        changes = await self._pulse("disconnect", {connection: account}, now or cutoff, cutoff)
        status = changes[connection]
        if status and now is not None:
            await self._record({account}, now)
        return account if status == 2 else None

    async def expire(self, cutoff: datetime) -> UUID | None:
        account = await self.redis.eval(_EXPIRE, 1, self.prefix + "index", cutoff.timestamp())
        return UUID(account) if account else None
