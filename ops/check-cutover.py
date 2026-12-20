"""Check existing read paths under the Chat login without issuing credentials."""

import asyncio

from simplechat.bootstrap.services import Services
from simplechat.bootstrap.settings import Settings
from simplechat.media.infrastructure.storage import Storage
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine


async def main():
    settings = Settings.from_env("chat")
    engine = create_async_engine(
        settings.database_url,
        hide_parameters=True,
        connect_args={"server_settings": {"default_transaction_read_only": "on"}},
    )
    storage = Storage.from_env()
    if not storage:
        raise RuntimeError("Storage disabled")
    try:
        async with AsyncSession(engine) as session:
            services = Services(session, settings, storage)
            async with session.begin():
                members = (
                    await session.execute(
                        text("""
                    SELECT m.account_id,m.chat_id,m.id,least(50,count(msg.id))
                    FROM memberships m JOIN chats c ON c.id=m.chat_id
                    LEFT JOIN messages msg ON msg.chat_id=c.id
                    WHERE c.closed_at IS NULL GROUP BY m.id
                    """)
                    )
                ).all()
                assets = (
                    await session.execute(
                        text("""
                    SELECT a.id, a.message_id, a.chat_id, coalesce(member.account_id,a.owner_id),a.has_preview
                    FROM media_assets a LEFT JOIN LATERAL
                    (SELECT account_id FROM memberships WHERE chat_id=a.chat_id LIMIT 1) member ON true
                    WHERE a.status='attached' AND (a.chat_id IS NULL OR member.account_id IS NOT NULL)
                    """)
                    )
                ).all()
            for user, chat, membership, count in members:
                page = await services.messaging.history(user, chat)
                if page.membership_id != membership or len(page.items) != count:
                    raise RuntimeError("History mismatch")
            for asset, message, chat, user, preview in assets:
                for variant in (False, True) if preview else (False,):
                    download = await services.media.download(
                        user,
                        message=message,
                        chat=chat if not message else None,
                        account=user if not chat else None,
                        preview=variant,
                    )
                    if not download.key.startswith(f"objects/{asset}/") or not storage.read(
                        download.key, 0, 0
                    ):
                        raise RuntimeError("Asset mismatch")
            print(f"Chat read paths OK for {len(members)} memberships and {len(assets)} assets")
    finally:
        await engine.dispose()


asyncio.run(main())
