"""Profile avatars are independent of message cursors and read positions."""

import asyncio
import json

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from simplechat.media.infrastructure.storage import Storage
from tests.integration import test_media
from tests.integration.test_api import PASSWORD, Session, auth, open_direct
from tests.integration.test_groups import account, group, items, join
from tests.integration.test_media import picture, upload
from tests.socket_client import web_socket

pytestmark = pytest.mark.integration
api = test_media.api
users = test_media.users
admin = test_media.admin
objects = test_media.objects


async def test_profile_avatar_refreshes_owner_and_existing_chats(
    objects: Storage, api: AsyncClient, users: tuple[Session, Session], app: FastAPI
) -> None:
    alice, bob = users
    other = (
        (await api.post("sessions", json={"login": "private_alice", "password": PASSWORD}))
        .raise_for_status()
        .json()
    )

    async def snapshot(session: Session):
        return (await api.get("chats", headers=auth(session))).raise_for_status().json()

    async def socket(session: Session):
        ticket = (await api.post("sessions/ws-tickets", headers=auth(session))).json()["ticket"]
        return web_socket(app, ticket)

    async def save() -> str:
        grant = await upload(api, auth(alice), None, picture(), "avatar")
        data = {"asset_id": grant["asset_id"]}
        assert (await api.put("me/avatar", headers=auth(alice), json=data)).status_code == 204
        return grant["asset_id"]

    first = await save()
    assert (await snapshot(other))["own_avatar_id"] == first
    direct = await open_direct(api, bob, alice)
    assert direct["avatar_id"] == first
    assert (await snapshot(alice))["items"] == []
    async with await socket(other) as mine, await socket(bob) as peer:
        for queue in (mine, peer):
            assert json.loads((await queue.get())["text"])["type"] == "ready"
        second = await save()
        assert second != first
        for queue in (mine, peer):
            event = await asyncio.wait_for(queue.get(), 3)
            assert json.loads(event["text"]) == {"type": "user.changed", "v": 1}

    assert (await snapshot(other))["own_avatar_id"] == second
    assert (await snapshot(other))["items"] == []
    assert (await items(api, bob)) == [{**direct, "avatar_id": second}]
    url = f"profiles/{account(alice)}/avatar"
    assert (await api.get(url, headers=auth(bob))).headers["content-type"] == "image/jpeg"

    shared = await group(api, alice)
    await join(api, alice, shared, bob)
    people = await items(api, bob, f"chats/{shared['chat_id']}/members")
    assert {p["account_id"]: p["avatar_id"] for p in people} == {
        account(alice): second,
        account(bob): None,
    }
    for _ in range(2):
        assert (await api.delete("me/avatar", headers=auth(alice))).status_code == 204
    assert (await snapshot(other))["own_avatar_id"] is None
    assert (await api.get(url, headers=auth(bob))).status_code == 404
