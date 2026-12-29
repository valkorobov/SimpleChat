"""Fail closed if a participant still receives media during a Calls upgrade."""

import asyncio
import os

import httpx
from redis.exceptions import RedisError

from simplechat.bootstrap.call_runtime import _pool
from simplechat.calls.infrastructure.groups import Rooms
from simplechat.calls.infrastructure.livekit import GroupPolicy, LiveKit
from simplechat.sync.infrastructure.notifications import CHANNEL


async def main() -> None:
    config = GroupPolicy.load()
    if not config.enabled:
        raise SystemExit("Не удалось проверить настройки групповых звонков.")
    # Guests have no account busy key. They can hold the remaining reservations
    # while the last host reconnects, even if the SFU roster is still empty.
    try:
        async with _pool(os.environ["SIMPLECHAT_REDIS_URL"], 1) as redis:
            rooms = Rooms(redis, CHANNEL)
            if not await redis.exists(rooms.drains[0]):
                raise SystemExit("Сначала запретите новые звонки через drain.")
            if any(room.started for room in await rooms.snapshots(await rooms.active())):
                raise SystemExit("Дождитесь завершения активных групповых звонков.")
    except (RedisError, KeyError, ValueError, OSError):
        raise SystemExit("Не удалось подтвердить остановку комнат Calls.") from None
    sfu = LiveKit(config)
    try:
        try:
            result = await sfu.http.post(
                config.internal + "/twirp/livekit.RoomService/ListRooms",
                json={},
                headers={"Authorization": "Bearer " + sfu.jwt({"roomList": True})},
            )
            result.raise_for_status()
            for item in result.json().get("rooms", []):
                if item["name"].startswith("sc-") and (
                    item.get("numParticipants", 0) or item.get("num_participants", 0)
                ):
                    raise SystemExit(
                        "В LiveKit остались активные участники. Повторите после завершения звонков."
                    )
        except (httpx.HTTPError, ValueError, KeyError, OSError) as exc:
            raise SystemExit("Не удалось подтвердить остановку комнат LiveKit.") from exc
    finally:
        await sfu.close()


if __name__ == "__main__":
    asyncio.run(main())
