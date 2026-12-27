"""A preview preference belongs to exactly one registered iOS session."""

import base64
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sqlalchemy import func, select

from simplechat.notifications.infrastructure.persistence import PushDevice, PushJob, schedule
from simplechat.notifications.infrastructure.worker import Database
from tests.integration import test_notifications
from tests.integration.test_api import Session, auth
from tests.integration.test_notifications import DEVICE, TOKEN, put

pytestmark = pytest.mark.integration
api = test_notifications.api
admin = test_notifications.admin
users = test_notifications.users
provider = test_notifications.provider
database = test_notifications.database


def public_key() -> bytes:
    key = ec.generate_private_key(ec.SECP256R1()).public_key()
    return key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def full(key: bytes) -> dict[str, object]:
    return {"version": 1, "mode": "full", "public_key": base64.b64encode(key).decode("ascii")}


async def device(database: Database) -> PushDevice:
    async with database() as session:
        return (await session.scalars(select(PushDevice))).one()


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
    membership = uuid4()
    async with database.begin() as session:
        # A legacy client can receive chat messages but cannot open a group change.
        await schedule(
            session, first.account_id, first.bound_at, membership_id=membership, membership_seq=1
        )
        await schedule(
            session, first.account_id, first.bound_at, membership_id=membership, message_id=uuid4()
        )
        original_job = (await session.scalars(select(PushJob.id))).one()

    for key in (public_key(), public_key(), None):
        preview = full(key) if key else {"version": 1, "mode": "hidden"}
        response = await api.put(
            DEVICE, headers=auth(alice), json={"token": TOKEN, "preview": preview}
        )
        assert response.status_code == 204
        updated = await device(database)
        assert (updated.id, updated.bound_at) == (first.id, first.bound_at)
        assert (updated.preview_version, updated.preview_public_key) == (1, key)
        async with database.begin() as session:
            await schedule(
                session,
                first.account_id,
                updated.registered_at,
                membership_id=membership,
                membership_seq=2,
            )
            assert await session.get(PushJob, original_job) is not None
            assert (
                await session.scalars(
                    select(PushJob.membership_seq).where(PushJob.membership_seq.is_not(None))
                )
            ).one() == 2

    await put(api, alice)
    legacy = await device(database)
    assert legacy.id == first.id and legacy.preview_version is None
    assert legacy.preview_public_key is None
    await put(api, boris)
    rebound = await device(database)
    assert rebound.id != first.id and rebound.session_id == UUID(boris["session_id"])
    async with database() as session:
        assert await session.scalar(select(func.count()).select_from(PushJob)) == 0
