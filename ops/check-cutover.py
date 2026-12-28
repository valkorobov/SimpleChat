"""Verify existing history and files without issuing user credentials.

Run on the host. A private pipe carries authorized object keys from Chat
to a one-off probe with the same MinIO reader credentials as File Delivery.
"""

import asyncio
import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from uuid import UUID


async def authorize():
    from simplechat.bootstrap.services import Services
    from simplechat.bootstrap.settings import Settings
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    settings = Settings.from_env("chat")
    engine = create_async_engine(
        settings.database_url,
        hide_parameters=True,
        connect_args={"server_settings": {"default_transaction_read_only": "on"}},
    )
    try:
        async with AsyncSession(engine) as session:
            services = Services(session, settings)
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
            count = 0
            for asset, message, chat, user, preview in assets:
                for variant in (False, True) if preview else (False,):
                    download = await services.media.download(
                        user,
                        message=message,
                        chat=chat if not message else None,
                        account=user if not chat else None,
                        preview=variant,
                    )
                    suffix = "preview" if variant else "content"
                    if download.key != f"objects/{asset}/{suffix}":
                        raise RuntimeError("Asset mismatch")
                    print(download.key)
                    count += 1
            print(f"done {count}")
            print(
                f"Chat checked {len(members)} memberships and {len(assets)} assets",
                file=sys.stderr,
            )
    finally:
        await engine.dispose()


def read_objects():
    from simplechat.media.infrastructure.storage import Storage

    storage = Storage.from_env()
    if not storage:
        raise RuntimeError("Storage disabled")
    for count, line in enumerate(sys.stdin):
        key = line.rstrip("\n")
        if key == f"done {count}":
            if sys.stdin.read():
                raise RuntimeError("Unexpected trailing data")
            print(f"File Delivery storage probe checked {count} objects")
            return
        prefix, asset, variant = key.split("/")
        if (
            prefix != "objects"
            or str(UUID(asset)) != asset
            or variant not in {"content", "preview"}
        ):
            raise RuntimeError("Unexpected asset")
        body, size = storage.open_stream(key, (0, 0))
        with closing(body):
            if size != 1 or len(body.read(1)) != 1:
                raise RuntimeError("Could not read the first byte")
    raise RuntimeError("Chat verification interrupted")


def verify():
    script = Path(__file__).resolve()
    backend = script.parents[1] / "backend"
    compose = [
        "docker",
        "compose",
        "--project-directory",
        str(backend),
        "-f",
        str(backend / "compose.yaml"),
        "-f",
        str(script.parent / "file-delivery-probe.compose.yaml"),
    ]
    # Check the live service uses the same restricted identity as the probe.
    # Never fetch secrets via inspect or include them on a command line.
    subprocess.run(
        [
            *compose,
            "exec",
            "-T",
            "file-delivery",
            "sh",
            "-ec",
            (
                "test -x /usr/local/bin/file-delivery && "
                'test "$SIMPLECHAT_S3_ACCESS_KEY" = simplechat-delivery && '
                'test "$SIMPLECHAT_S3_BUCKET" = simplechat-media && '
                'test "$SIMPLECHAT_S3_ENDPOINT" = http://minio:9000'
            ),
        ],
        stdin=subprocess.DEVNULL,
        check=True,
    )
    run = ["python", "-c", script.read_text()]
    with subprocess.Popen(
        [*compose, "exec", "-T", "chat", *run, "chat"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
    ) as chat:
        assert chat.stdout
        with chat.stdout:
            delivery = subprocess.run(
                [
                    *compose,
                    "run",
                    "--rm",
                    "--no-deps",
                    "-T",
                    "file-delivery-probe",
                    *run,
                    "file-delivery",
                ],
                stdin=chat.stdout,
                check=False,
            )
        if chat.wait() or delivery.returncode:
            raise SystemExit("Cutover verification failed")


if __name__ == "__main__":
    if not sys.argv[1:]:
        verify()
    elif sys.argv[1:] == [os.environ.get("SIMPLECHAT_SERVICE")]:
        try:
            if sys.argv[1] == "chat":
                asyncio.run(authorize())
            elif sys.argv[1] == "file-delivery":
                read_objects()
            else:
                raise ValueError("Unexpected role")
        except Exception as error:  # noqa: BLE001 - never log object keys or SQL parameters
            raise SystemExit(
                f"Verification failed in {sys.argv[1]} ({type(error).__name__})"
            ) from None
    else:
        raise SystemExit("Run this script on the host without arguments")
