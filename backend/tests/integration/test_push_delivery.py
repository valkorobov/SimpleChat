"""Public registration through the isolated services to the final, device-specific APNs body."""

import base64
import json
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ec import (
    SECP256R1,
    EllipticCurvePrivateKey,
    generate_private_key,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sqlalchemy import text

from simplechat.bootstrap.notifications import RemoteAccess
from simplechat.bootstrap.settings import Settings
from simplechat.notifications.infrastructure.worker import Database, claim, deliver
from tests.integration import test_media, test_notifications
from tests.integration.test_api import PASSWORD, Session, auth, open_direct
from tests.integration.test_approvals import require_device
from tests.integration.test_groups import account, group, join, membership
from tests.integration.test_message_actions import command, send
from tests.integration.test_message_replies import reply
from tests.integration.test_notifications import DEVICE, TOKEN, Provider, put, take
from tests.integration.test_push_registration import full
from tests.integration.test_security import events, read

pytestmark = pytest.mark.integration
api = test_notifications.api
admin = test_notifications.admin
users = test_notifications.users
alice_other_device = test_notifications.alice_other_device
provider = test_notifications.provider
database = test_notifications.database
objects = test_media.objects
HIDDEN = {"version": 1, "mode": "hidden"}


async def register(
    api: httpx.AsyncClient, user: Session, key: EllipticCurvePrivateKey | None, token: str = TOKEN
) -> None:
    options = (
        full(key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))
        if key
        else HIDDEN
    )
    body = {"token": token, "preview": options}
    (await api.put(DEVICE, headers=auth(user), json=body)).raise_for_status()


def preview(request: httpx.Request, user: Session, key: EllipticCurvePrivateKey) -> dict[str, str]:
    data = json.loads(request.content)
    assert data["aps"]["mutable-content"] == 1 and data["preview"]["version"] == 1
    dest = (
        data["event_id"]
        if data["kind"] == "security"
        else f"{data['chat_id']}|{data['membership_id']}"
    )
    info = f"simplechat.push.v1|{account(user)}|{data['kind']}|{dest}".encode()
    encrypted = base64.b64decode(data["preview"]["ciphertext"], validate=True)
    suite = Suite(KEM.P256, KDF.HKDF_SHA256, AEAD.AES_256_GCM)
    return json.loads(suite.decrypt(encrypted, key, info))


async def process(
    database: Database, provider: Provider, settings: Settings, count: int = 1
) -> None:
    for _ in range(count):
        await deliver(
            database, provider.apns, AESGCM(settings.push_key), await take(database), RemoteAccess()
        )
    assert await claim(database) is None


async def test_two_devices_receive_different_previews_of_same_edited_reply(
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    alice_other_device: Session,
    provider: Provider,
    database: Database,
    settings: Settings,
) -> None:
    alice, boris = users
    owner = await group(api, boris)
    peer = await join(api, boris, owner, alice)
    original = await send(api, alice, peer, command("Private quote"))
    key = generate_private_key(SECP256R1())
    await register(api, alice, key)
    await register(api, alice_other_device, None, "bb" * 32)
    sent = await send(api, boris, owner, reply("Before edit", original))
    (
        await api.patch(
            f"messages/{sent['message_id']}",
            headers=membership(boris, owner),
            json={"text": "Встречаемся здесь https://map.test/?private=yes", "expected_version": 1},
        )
    ).raise_for_status()
    await process(database, provider, settings, 2)
    visible, hidden = sorted(provider.requests, key=lambda req: req.url.path)
    assert visible.url.path.endswith(TOKEN)
    assert preview(visible, alice, key) == {
        "title": owner["title"],
        "body": "Boris · Ответ · Ссылка — Встречаемся здесь",
    }
    assert json.loads(hidden.content) == {
        "aps": {"alert": {"body": "Новое сообщение"}, "sound": "default"},
        "kind": "message",
        "membership_id": peer["membership_id"],
        "chat_id": owner["chat_id"],
    }
    for item in (
        "Private quote",
        "Before edit",
        "Встречаемся",
        "Boris",
        "map.test",
        owner["title"],
    ):
        assert item.encode() not in visible.content


async def test_retry_uses_latest_key_and_honors_opt_out_during_access_check(
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    provider: Provider,
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    first, second = generate_private_key(SECP256R1()), generate_private_key(SECP256R1())
    await register(api, boris, first)
    await send(api, alice, chat, command("Завтра?"))
    provider.status = 503
    await process(database, provider, settings)
    assert preview(provider.requests[0], boris, first) == {"title": "Alice", "body": "Завтра?"}
    await register(api, boris, second)
    async with database.begin() as db:
        await db.execute(text("UPDATE push_jobs SET available_at=now()"))
    provider.status = 200
    await process(database, provider, settings)
    assert preview(provider.requests[1], boris, second)["body"] == "Завтра?"
    await send(api, alice, chat, command("Подробности"))
    original = RemoteAccess.message

    async def disable(*args, **kwargs):
        result = await original(*args, **kwargs)
        assert result.content is not None
        await register(api, boris, None)
        return result

    monkeypatch.setattr(RemoteAccess, "message", disable)
    await process(database, provider, settings)
    assert len(provider.requests) == 3
    assert "preview" not in json.loads(provider.requests[2].content)


async def test_join_and_exclusion_route_to_observer_and_suppress_stale_alerts(
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    admin: Session,
    provider: Provider,
    database: Database,
    settings: Settings,
) -> None:
    alice, boris = users
    chat = await group(api, alice)
    observer = await join(api, alice, chat, admin)
    key = generate_private_key(SECP256R1())
    await register(api, admin, key)
    await register(api, alice, None, "aa" * 32)
    await register(api, boris, None, "bb" * 32)
    path = f"chats/{chat['chat_id']}/members/{account(boris)}"

    async def exclude() -> None:
        (await api.delete(path, headers=membership(alice, chat))).raise_for_status()

    await join(api, alice, chat, boris)
    await process(database, provider, settings)
    await exclude()
    await process(database, provider, settings)
    for request, body in zip(
        provider.requests, ("Новый участник — Boris", "Boris больше не в группе"), strict=True
    ):
        payload = json.loads(request.content)
        assert request.url.path.endswith(TOKEN)
        assert (
            payload["kind"] == "membership"
            and payload["membership_id"] == observer["membership_id"]
        )
        assert preview(request, admin, key) == {"title": chat["title"], "body": body}

    # The first join and removal are both obsolete, even if the second join also ends.
    await join(api, alice, chat, boris)
    await exclude()
    await join(api, alice, chat, boris)
    await exclude()
    await register(api, admin, None)
    await process(database, provider, settings, 4)
    assert len(provider.requests) == 3
    assert json.loads(provider.requests[-1].content) == {
        "aps": {"alert": {"body": "Состав группы изменился"}, "sound": "default"},
        "kind": "membership",
        "chat_id": chat["chat_id"],
        "membership_id": observer["membership_id"],
    }


@pytest.mark.parametrize("change", ["mute", "downgrade", "rejoin"])
async def test_pending_membership_push_rechecks_recipient(
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    admin: Session,
    provider: Provider,
    database: Database,
    settings: Settings,
    change: str,
) -> None:
    alice, boris = users
    chat = await group(api, alice)
    observer = await join(api, alice, chat, admin)
    await register(api, admin, None)
    await join(api, alice, chat, boris)
    path = f"chats/{chat['chat_id']}"
    if change == "mute":
        (
            await api.patch(
                path + "/preferences", headers=membership(admin, observer), json={"muted": True}
            )
        ).raise_for_status()
    elif change == "downgrade":
        await put(api, admin)
    else:
        (await api.post(path + "/leave", headers=membership(admin, observer))).raise_for_status()
        await join(api, alice, chat, admin)
    await process(database, provider, settings)
    assert not provider.requests


async def test_new_login_only_warns_prior_devices_even_when_new_session_reads_event(
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    provider: Provider,
    database: Database,
    settings: Settings,
) -> None:
    alice, _ = users
    key = generate_private_key(SECP256R1())
    await register(api, alice, key)
    other = (
        (
            await api.post(
                "sessions",
                json={"login": "private_alice", "password": PASSWORD},
                headers={"X-Device-Name": "iPad", "X-Device-OS": "iPadOS 26"},
            )
        )
        .raise_for_status()
        .json()
    )
    await register(api, other, None, "ef" * 32)
    [login] = (await events(api, other, important=True))["items"]
    (await read(api, other, login["id"])).raise_for_status()
    assert (
        await RemoteAccess().security(
            UUID(account(alice)), UUID(other["session_id"]), login["id"], detailed=True
        )
        is None
    )
    await process(database, provider, settings)
    [request] = provider.requests
    assert request.url.path.endswith(TOKEN)
    assert json.loads(request.content)["event_id"] == login["id"]
    assert preview(request, alice, key) == {
        "title": "Новый вход в SimpleChat",
        "body": "iPad. Если это не вы, проверьте устройства.",
    }


async def test_web_login_only_exposes_recognized_browser_and_os(
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    provider: Provider,
    database: Database,
    settings: Settings,
) -> None:
    alice, _ = users
    key = generate_private_key(SECP256R1())
    await register(api, alice, key)
    headers = {
        "X-SimpleChat-Client": "web",
        "X-CSRF-Protection": "1",
        "Origin": "https://chat.test",
        "User-Agent": "Mozilla/5.0 (Macintosh) private-name Version/18.0 Safari/605.1.15",
    }
    (
        await api.post(
            "sessions", headers=headers, json={"login": "private_alice", "password": PASSWORD}
        )
    ).raise_for_status()
    await process(database, provider, settings)
    [request] = provider.requests
    assert preview(request, alice, key) == {
        "title": "Новый вход в SimpleChat",
        "body": "Safari на macOS. Если это не вы, проверьте устройства.",
    }


async def test_only_claiming_approved_session_sends_login_warning(
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    provider: Provider,
    database: Database,
    settings: Settings,
) -> None:
    alice, _ = users
    device = await require_device(api, alice)
    await register(api, alice, generate_private_key(SECP256R1()))
    pending = (
        (await api.post("sessions", json={"login": "private_alice", "password": PASSWORD}))
        .raise_for_status()
        .json()
    )
    path = "approvals/" + pending["request_id"]
    options = (await api.post(path + "/options")).raise_for_status().json()
    (await api.post(path + "/approve", json=device.sign(options))).raise_for_status()
    await process(database, provider, settings, 2)
    for request in provider.requests:
        assert json.loads(request.content)["aps"]["alert"]["body"] == "Событие безопасности"
        assert "preview" not in json.loads(request.content)
    (await api.post(path + "/claim", json={"secret": pending["secret"]})).raise_for_status()
    await process(database, provider, settings)
    assert len(provider.requests) == 3
    assert (
        json.loads(provider.requests[-1].content)["aps"]["alert"]["body"]
        == "Новый вход в SimpleChat"
    )


async def test_photo_reply_with_a_link_in_the_caption(
    objects,
    api: httpx.AsyncClient,
    users: tuple[Session, Session],
    provider: Provider,
    database: Database,
    settings: Settings,
) -> None:
    alice, boris = users
    owner = await group(api, alice)
    peer = await join(api, alice, owner, boris)
    key = generate_private_key(SECP256R1())
    await register(api, boris, key)
    original = await send(api, boris, peer, command("Где встречаемся?"))
    grant = await test_media.upload(api, membership(alice, owner), owner, test_media.picture())
    await send(
        api,
        alice,
        owner,
        {
            "client_message_id": str(uuid4()),
            "kind": "photo",
            "asset_id": grant["asset_id"],
            "caption": "У вокзала https://example.test/point?hidden=yes",
            "reply_to_message_id": original["message_id"],
        },
    )
    await process(database, provider, settings)
    [request] = provider.requests
    assert preview(request, boris, key) == {
        "title": owner["title"],
        "body": "Alice · Ответ · Фото · Ссылка — У вокзала",
    }
