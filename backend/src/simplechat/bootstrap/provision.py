"""Provision isolated service logins after Alembic, using the migration login only."""

import asyncio
import os
import re

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from simplechat.bootstrap.settings import database_url

TABLES = {
    "identity": (
        "accounts profiles invites invite_redemptions security_preferences security_events "
        "auth_keys auth_challenges sessions refresh_tokens refresh_operations ws_tickets "
        "approval_requests protection_operations recovery_codes recovery_contacts recovery_requests"
    ),
    "chat": (
        "chat_profiles chats direct_chats memberships read_receipts membership_history "
        "user_blocks group_invites media_assets messages message_reactions chat_events chat_event_floors"
    ),
    "media": "media_jobs",
    "notifications": "push_devices push_jobs",
    "realtime": "account_presence presence_connections",
}


async def provision(conn: AsyncConnection) -> None:
    db = await conn.scalar(text("SELECT quote_ident(current_database())"))
    for name, tables in TABLES.items():
        password = os.environ.get(f"SIMPLECHAT_{name.upper()}_PASSWORD", "")
        if not re.fullmatch("[0-9a-f]{64}", password):
            raise ValueError(f"Invalid database password for {name}. Run ./simplechat backend-up")
        role = f"sc_{name}"
        if not await conn.scalar(
            text("SELECT 1 FROM pg_roles WHERE rolname=:role"), {"role": role}
        ):
            await conn.exec_driver_sql(f"CREATE ROLE {role} LOGIN")
        await conn.exec_driver_sql(f"ALTER ROLE {role} PASSWORD '{password}'")
        await conn.exec_driver_sql(
            f"ALTER ROLE {role} IN DATABASE {db} SET simplechat.service TO '{name}'"
        )
        await conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {role}")
        await conn.exec_driver_sql(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {', '.join(tables.split())} TO {role}"
        )
        if name in {"chat", "media", "identity"}:
            await conn.exec_driver_sql(f"GRANT SELECT, INSERT, DELETE ON service_outbox TO {role}")
        if name in {"chat", "media", "notifications"}:
            await conn.exec_driver_sql(f"GRANT SELECT, INSERT ON service_inbox TO {role}")


async def main() -> None:
    engine = create_async_engine(database_url(), hide_parameters=True)
    try:
        async with engine.begin() as conn:
            await provision(conn)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
