from dataclasses import dataclass
from uuid import UUID

from redis.asyncio import Redis


@dataclass(slots=True)
class RedisSignals:
    redis: Redis
    channel: str

    async def presence_changed(self, account_ids: set[UUID]) -> None:
        # The subject, status and timestamp are only available via an authorized snapshot.
        if account_ids:
            async with self.redis.pipeline(transaction=False) as pipe:
                for uid in account_ids:
                    pipe.publish(self.channel, f"presence:{uid}")
                await pipe.execute()
