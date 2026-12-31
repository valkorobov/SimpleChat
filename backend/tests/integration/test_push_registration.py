"""A preview preference belongs to exactly one registered iOS session."""

import base64
from uuid import UUID

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sqlalchemy import text

from tests.integration import test_notifications
from tests.integration.test_api import Session, auth
from tests.integration.test_notifications import DEVICE, TOKEN, Database, put

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("registration_keys")]
api = test_notifications.api
admin = test_notifications.admin
users = test_notifications.users
database = test_notifications.database


def public_key() -> bytes:
    key = ec.generate_private_key(ec.SECP256R1()).public_key()
    return key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def full(key: bytes) -> dict[str, object]:
    return {"version": 1, "mode": "full", "public_key": base64.b64encode(key).decode("ascii")}


async def device(database: Database):
    async with database() as session:
        return (await session.execute(text("SELECT * FROM push_devices"))).one()


async def test_invalid_preview_never_replaces_valid_registration(
    api: httpx.AsyncClient, admin: Session, database: Database
) -> None:
    key = public_key()
    body = {"token": TOKEN, "preview": full(key)}
    assert (await api.put(DEVICE, headers=auth(admin), json=body)).status_code == 204
    before = await device(database)
    for preview in (
        {"version": 1, "mode": "full"},
        {"version": 1, "mode": "full", "public_key": "!" * 88},
        {"version": 1, "mode": "other"},
        full(key) | {"version": True},
        full(key) | {"version": 2},
        full(key) | {"mode": "hidden"},
        full(key[:-1]),
        full(b"\x04" + bytes(64)),
    ):
        response = await api.put(DEVICE, headers=auth(admin), json=body | {"preview": preview})
        assert response.status_code == 422 and response.json() == {"code": "invalid_request"}
    after = await device(database)
    assert after.preview_public_key == key
    assert after.registered_at == before.registered_at


async def test_preview_changes_keep_binding_and_jobs_until_reassignment(
    api: httpx.AsyncClient, users: tuple[Session, Session], database: Database
) -> None:
    alice, boris = users
    await put(api, alice)
    first = await device(database)
    assert first.preview_version is None and first.preview_public_key is None
    # A future job exercises the foreign-key cascade without contacting APNs.
    async with database.begin() as session:
        original_job = await session.scalar(
            text("""INSERT INTO push_jobs(device_id,event_id,available_at)
                    VALUES (:id,1,now()+interval '1 day') RETURNING id"""),
            {"id": first.id},
        )
    for key in (public_key(), public_key(), None):
        preview = full(key) if key else {"version": 1, "mode": "hidden"}
        response = await api.put(
            DEVICE, headers=auth(alice), json={"token": TOKEN, "preview": preview}
        )
        assert response.status_code == 204
        updated = await device(database)
        assert (updated.id, updated.bound_at) == (first.id, first.bound_at)
        assert (updated.preview_version, updated.preview_public_key) == (1, key)
        async with database() as session:
            assert await session.scalar(text("SELECT id FROM push_jobs")) == original_job

    await put(api, alice)
    legacy = await device(database)
    assert legacy.id == first.id and legacy.preview_version is None
    assert legacy.preview_public_key is None
    await put(api, boris)
    rebound = await device(database)
    assert rebound.id != first.id and rebound.session_id == UUID(boris["session_id"])
    async with database() as session:
        assert await session.scalar(text("SELECT count(*) FROM push_jobs")) == 0
