import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.integration


async def test_migrations_match_models_and_reverse(
    engine: AsyncEngine, alembic_config: Config
) -> None:
    def round_trip(connection: Connection) -> None:
        alembic_config.attributes["connection"] = connection
        command.check(alembic_config)
        command.downgrade(alembic_config, "base")
        assert set(inspect(connection).get_table_names()) <= {"alembic_version"}
        command.upgrade(alembic_config, "head")
        command.check(alembic_config)

    async with engine.begin() as connection:
        await connection.run_sync(round_trip)
