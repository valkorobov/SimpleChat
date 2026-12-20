import asyncio

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from simplechat.bootstrap import directory, transport
from simplechat.bootstrap.settings import database_url
from simplechat.conversations.infrastructure.persistence import models as conversations
from simplechat.identity.infrastructure.persistence import (
    approvals,
    factors,
    recovery,
    security,
    sessions,
)
from simplechat.identity.infrastructure.persistence import models as identity
from simplechat.media.infrastructure.persistence import models as media
from simplechat.messaging.infrastructure.persistence import models as messaging
from simplechat.notifications.infrastructure import persistence as notifications
from simplechat.shared.database import Base
from simplechat.sync.infrastructure.persistence import models as sync

model_registry = (
    directory,
    transport,
    conversations,
    identity,
    sessions,
    factors,
    approvals,
    recovery,
    security,
    notifications,
    messaging,
    sync,
    media,
)


def migrate(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=Base.metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def run_online() -> None:
    engine = create_async_engine(database_url(), poolclass=pool.NullPool)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(migrate)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    context.configure(url=database_url(), target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
elif context.config.attributes.get("connection") is not None:
    migrate(context.config.attributes["connection"])
else:
    asyncio.run(run_online())
