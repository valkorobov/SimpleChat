"""Read one DLQ record by exact Kafka coordinates. Reapply only in its owning service."""

import argparse
import asyncio
import json
import os
from functools import partial

from aiokafka import AIOKafkaConsumer, TopicPartition
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from simplechat.bootstrap import directory, media, notifications, profile, realtime, transport
from simplechat.bootstrap.dead_letters import OWNERS, TOPIC, Letter, key_from_env
from simplechat.bootstrap.settings import database_url
from simplechat.bootstrap.transport import Event, Handler, apply_once, decode_event
from simplechat.notifications.infrastructure.webpush import WebPush
from simplechat.shared import telemetry
from simplechat.sync.infrastructure.redis_runtime import RedisRuntime

HANDLERS: dict[str, Handler] = {
    "chat-media": media.receive_result,
    "media": media.receive_command,
    "notifications.v1": notifications.handle,
}


async def apply(group: str, event: Event) -> None:
    if group == "realtime.v1":
        redis = Redis.from_url(
            os.environ["SIMPLECHAT_REDIS_URL"],
            socket_timeout=3,
            socket_connect_timeout=2,
            decode_responses=True,
        )
        try:
            await realtime.forward(RedisRuntime(redis), event)
        finally:
            await redis.aclose()
        return
    engine = create_async_engine(database_url(), hide_parameters=True)
    try:
        async with engine.connect() as conn:
            if (
                await conn.scalar(text("SELECT current_setting('simplechat.service',true)"))
                != OWNERS[group][0]
            ):
                raise ValueError("Wrong service login")
        database = async_sessionmaker(engine, expire_on_commit=False)
        if group in (profile.GROUP, directory.GROUP):
            receive = profile.receive if group == profile.GROUP else directory.receive
            async with transport.http_pool():
                await receive(database, event)
        else:
            handler = HANDLERS[group]
            if group == "notifications.v1":
                # The CLI runs outside the service lifespan. Use the same
                # pilot and activation time even for a delayed manual replay.
                web = WebPush.from_env()
                if web is not None:
                    handler = partial(notifications.handle, policy=web.policy)
                    await web.close()
            await apply_once(database, group, handler, event)
    finally:
        await engine.dispose()


async def run(action: str, group: str, partition: int, offset: int) -> None:
    if os.getenv("SIMPLECHAT_SERVICE") != OWNERS[group][0] or min(partition, offset) < 0:
        raise ValueError("Wrong service or position")
    consumer = AIOKafkaConsumer(
        bootstrap_servers=os.environ["SIMPLECHAT_KAFKA_BOOTSTRAP_SERVERS"],
        group_id=None,
        enable_auto_commit=False,
        auto_offset_reset="none",
        max_partition_fetch_bytes=2 * 1024 * 1024,
    )
    try:
        await consumer.start()
        tp = TopicPartition(TOPIC, partition)
        consumer.assign([tp])
        consumer.seek(tp, offset)
        message = await consumer.getone(tp)
        if message.offset != offset:
            raise ValueError("Missing or expired record")
        letter = Letter.model_validate_json(message.value)
        key, value = letter.open(key_from_env(), group, message.key)
    finally:
        await consumer.stop()
    # Do not log the decrypted content or any exception carrying the original record.
    print(json.dumps({"action": action, "source": letter.source.model_dump(mode="json")}))
    if action == "replay":
        event = decode_event(letter.source.topic, key, value)
        with telemetry.span("kafka.replay", source=letter.source.traceparent, linked=True):
            await apply(group, event)
        print("Replayed or already applied")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("show", "replay"))
    parser.add_argument("group", choices=sorted(OWNERS))
    parser.add_argument("partition", type=int)
    parser.add_argument("offset", type=int)
    args = parser.parse_args()
    try:
        async with asyncio.timeout(30):
            await run(args.action, args.group, args.partition, args.offset)
    except Exception as error:
        raise SystemExit(
            f"DLQ operation failed ({type(error).__name__}). Check service, position, key and handler."
        ) from None


if __name__ == "__main__":
    asyncio.run(main())
