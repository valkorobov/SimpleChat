import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import MetaData, inspect
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from simplechat.bootstrap import databases
from simplechat.bootstrap.settings import Settings
from simplechat.shared.database import Base

pytestmark = pytest.mark.integration


async def test_offline_upgrade_and_reverse(
    legacy_engine: AsyncEngine, alembic_config: Config
) -> None:
    def round_trip(connection: Connection) -> None:
        alembic_config.attributes["connection"] = connection
        command.downgrade(alembic_config, "base")
        assert set(inspect(connection).get_table_names()) <= {"alembic_version"}
        command.upgrade(alembic_config, "head")

    async with legacy_engine.begin() as connection:
        await connection.run_sync(round_trip)


@pytest.mark.parametrize("service", databases.TABLES)
async def test_service_schema_matches_models_and_is_repeatable(
    settings: Settings, service: str
) -> None:
    engine = create_async_engine(settings.database_url)
    metadata = MetaData()
    for table in databases.tables(service):
        Base.metadata.tables[table].to_metadata(metadata)

    def verify(connection: Connection) -> None:
        context = MigrationContext.configure(
            connection,
            opts={
                "include_object": lambda item, name, kind, reflected, other: (
                    name != "simplechat_schema"
                )
            },
        )
        assert not compare_metadata(context, metadata)

    try:
        async with engine.begin() as conn:
            raw = (await conn.get_raw_connection()).driver_connection
            await databases._schema(raw, service, False)
            await databases._schema(raw, service, True)
            await conn.run_sync(verify)
            await conn.exec_driver_sql("UPDATE simplechat_schema SET sha256='changed'")
            with pytest.raises(ValueError, match="Migration changed"):
                await databases._schema(raw, service, True)
    finally:
        await engine.dispose()
