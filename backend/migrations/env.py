import asyncio

from alembic import context
from sqlalchemy import MetaData, pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from simplechat.bootstrap.settings import database_url
from simplechat.shared.database import Base

# Frozen offline bridge for databases created before the service cutover.
# New revisions belong in migrations/services/<owner>.
# Retain the constraint names referenced by the historical downgrade/upgrade steps.
legacy = MetaData(naming_convention=Base.metadata.naming_convention)


def migrate(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=legacy, compare_type=True)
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
    context.configure(url=database_url(), target_metadata=legacy, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
elif context.config.attributes.get("connection") is not None:
    migrate(context.config.attributes["connection"])
else:
    asyncio.run(run_online())
