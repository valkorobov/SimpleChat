"""Explicit operator commands. Starting the API never seeds the database."""

import argparse
import asyncio
import json
import secrets
import sys
import warnings
from getpass import GetPassWarning, getpass

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from simplechat.bootstrap.journal import ServiceJournal
from simplechat.bootstrap.settings import database_url
from simplechat.identity.application.use_cases import AccountService
from simplechat.identity.infrastructure.integrations import Argon2Passwords, InviteSecrets
from simplechat.identity.infrastructure.persistence.repositories import SqlAccountStore
from simplechat.shared.database import SqlUnitOfWork
from simplechat.shared.errors import AppError
from simplechat.shared.runtime import RandomIds, SystemClock


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m simplechat.cli", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    admin = commands.add_parser(
        "bootstrap-admin", help="Создать первого администратора в пустой БД", allow_abbrev=False
    )
    admin.add_argument("--login", help="Приватный логин")
    admin.add_argument("--username", help="Публичное имя пользователя")
    admin.add_argument("--display-name", help="Отображаемое имя")
    commands.add_parser(
        "demo-invites",
        help="Выпустить два новых одноразовых приглашения в локальной БД разработки",
    )
    args, unknown = parser.parse_known_args()
    if unknown:
        parser.error("Неизвестные параметры. Пароль вводится только через терминал.")
    return args


def _password() -> str:
    # Never allow getpass to fall back to echoing a secret in a non-interactive shell.
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        password = getpass("Пароль администратора (12–128 символов): ")
        if password != getpass("Повторите пароль: "):
            raise AppError("password_mismatch")
        return password


async def _run(url: str, args: argparse.Namespace, password: str) -> None:
    engine = create_async_engine(url, hide_parameters=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            accounts = AccountService(
                SqlUnitOfWork(session),
                SqlAccountStore(session),
                Argon2Passwords(),
                InviteSecrets(),
                SystemClock(),
                RandomIds(),
                changes=ServiceJournal(session, "identity"),
            )
            if args.command == "demo-invites":
                invites = await accounts.demo_invites(password)
                codes = [invite.code for invite in invites]
                print(json.dumps({"codes": codes}, separators=(",", ":")))
            elif args.command == "bootstrap-admin":
                profile = await accounts.bootstrap_admin(
                    args.login, password, args.username, args.display_name
                )
                print(f"Создан администратор @{profile.username}")
    finally:
        await engine.dispose()


def main() -> int:
    args = _arguments()
    try:
        # Neither command handles sessions. No access to the API refresh key is needed.
        url = database_url()
        if args.command == "bootstrap-admin":
            args.login = args.login or input("Приватный логин: ")
            args.username = args.username or input("Публичное имя: ")
            args.display_name = args.display_name or input("Отображаемое имя: ")
            password = _password()
        else:
            password = secrets.token_urlsafe(32)
        asyncio.run(_run(url, args, password))
    except AppError as error:
        print(error.code, file=sys.stderr)
        return 1
    except (EOFError, GetPassWarning, KeyboardInterrupt):
        print("Для создания администратора нужен интерактивный терминал.", file=sys.stderr)
        return 1
    except (ValueError, OSError, SQLAlchemyError):
        print("Проверьте SIMPLECHAT_DATABASE_URL, соединение с БД и миграции.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
