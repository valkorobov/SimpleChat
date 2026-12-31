"""A browser's push credentials and opt-in belong to a single live Web session."""

import asyncio
import base64
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from simplechat.bootstrap import transport
from tests.integration import test_notifications
from tests.integration.test_api import Session, auth
from tests.integration.test_notifications import DEVICE, TOKEN, Database, put
from tests.integration.web_push import CALLS_ONLY, ORDINARY, PATH, bind, browser, registration

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("registration_keys")]
api = test_notifications.api
admin = test_notifications.admin
users = test_notifications.users
database = test_notifications.database
INITIAL = {"X-Binding-Revision": "initial"}


async def test_web_only_passive_and_csrf_protected(
    app: FastAPI, api: httpx.AsyncClient, admin: Session, identity_engine: AsyncEngine
) -> None:
    body = registration()
    native = auth(admin) | INITIAL
    assert (await api.get(PATH, headers=native)).status_code == 403
    assert (await api.put(PATH, headers=native, json=body)).status_code == 403
    assert (await api.delete(PATH, headers=native)).status_code == 403
    async with browser(app) as web:
        sid = UUID(web.headers["X-Session-Id"])
        account = UUID(admin["profile"]["account_id"])

        async def allowed(**fields):
            return await transport.post(
                "identity",
                "/internal/push/session",
                {"account_id": account, "session_id": sid, **fields},
            )

        assert not await allowed()
        assert await allowed(client="web")
        assert not await allowed(generation=9999, client="web")
        async with identity_engine.begin() as conn:
            started = await conn.scalar(
                text(
                    "UPDATE sessions SET last_user_activity_at=now()-interval '1 day' "
                    "WHERE id=:id RETURNING last_user_activity_at"
                ),
                {"id": sid},
            )
        web.headers["X-User-Activity"] = "1"
        assert (await web.put(DEVICE, json={"token": TOKEN})).status_code == 403
        assert (
            await web.put("notifications/voip-device", json={"device_secret": TOKEN})
        ).status_code == 403
        for header in ({"Origin": "https://other.test"}, {"X-CSRF-Protection": "0"}):
            assert (await web.put(PATH, json=body, headers=INITIAL | header)).status_code == 403
            assert (await web.delete(PATH, headers=INITIAL | header)).status_code == 403
        assert (await web.put(PATH, json=body)).status_code == 422
        assert (await web.delete(PATH)).status_code == 422
        assert (await web.get(PATH, headers={"X-Session-Id": str(uuid4())})).status_code == 401
        result = await web.get(PATH)
        assert result.headers["cache-control"] == "no-store"
        assert result.json()["revision"] == "initial"
        saved = await bind(web, body)
        response = await web.delete(PATH, headers={"X-Binding-Revision": saved["revision"]})
        assert response.status_code == 204
        async with identity_engine.connect() as conn:
            assert (
                await conn.scalar(
                    text("SELECT last_user_activity_at FROM sessions WHERE id=:id"), {"id": sid}
                )
                == started
            )


async def test_invalid_registration_does_not_replace_or_echo_secrets(app: FastAPI) -> None:
    body = registration()
    invalid_point = base64.urlsafe_b64encode(b"\x04" + bytes(64)).decode().rstrip("=")
    async with browser(app) as web:
        original = await bind(web, body)
        revision = {"X-Binding-Revision": original["revision"]}
        invalid = [
            registration("https://127.0.0.1/token"),
            registration("https://fcm.googleapis.com.other.test/token"),
            registration("https://fcm.googleapis.com:444/token"),
            registration("http://fcm.googleapis.com/token"),
            registration("https://fcm.googleapis.com/" + "a" * 2048),
            registration(mode="other"),
            registration(key_id="invalid.id"),
            registration() | {"session_id": str(uuid4())},
        ]
        for key, value in (("p256dh", invalid_point), ("auth", "A" * 21), ("auth", "Z" * 22)):
            data = registration()
            data["subscription"]["keys"][key] = value
            invalid.append(data)
        for events in (
            None,
            {"incoming_call": True},
            ORDINARY | {"incoming_call": 1},
            ORDINARY | {"message": "false"},
            ORDINARY | {"another": False},
            CALLS_ONLY | {"incoming_call": False},
        ):
            invalid.append(body | {"events": events})
        for data in invalid:
            result = await web.put(PATH, json=data, headers=revision)
            assert result.status_code == 422 and result.json() == {"code": "invalid_request"}
        assert (await web.get(PATH)).json() == original


async def test_binding_retry_preview_and_key_changes(app, database, cluster):
    body = registration()
    async with browser(app) as web:
        first = await bind(web, body)
        assert first["available"] and first["vapid"]["key_id"] == "current"
        assert first["binding"]["events"] == ORDINARY
        async with database() as db:
            device = (await db.execute(text("SELECT * FROM push_devices"))).one()
        assert str(device.id) == first["binding"]["binding_id"]
        endpoint = body["subscription"]["endpoint"].encode()
        raw = device.ciphertext
        assert endpoint not in raw
        assert endpoint in AESGCM(cluster.push_key).decrypt(
            raw[:12], raw[12:], b"web:" + device.id.bytes
        )
        assert (await web.put(PATH, headers=INITIAL, json=body)).status_code == 409
        assert await bind(web, body, first["revision"]) == first
        full = await bind(web, body | {"mode": "full"}, first["revision"])
        assert full["binding"] == first["binding"] | {"mode": "full"}
        assert full["revision"] != first["revision"]
        async with database() as db:
            assert await db.scalar(text("SELECT bound_at FROM push_devices")) == device.bound_at
        replacement = await bind(web, registration(), full["revision"])
        assert replacement["binding"]["binding_id"] != str(device.id)
        assert (
            await web.delete(PATH, headers={"X-Binding-Revision": full["revision"]})
        ).status_code == 409
        assert (await web.get(PATH)).json() == replacement


async def test_opt_out_fences_first_put_and_conflicting_tabs(app: FastAPI) -> None:
    async with browser(app) as web:
        assert (await web.delete(PATH, headers=INITIAL)).status_code == 204
        disabled = (await web.get(PATH)).json()
        assert disabled["binding"] is None and disabled["revision"] != "initial"
        assert (await web.put(PATH, headers=INITIAL, json=registration())).status_code == 409
        previous = {"X-Binding-Revision": disabled["revision"]}
        responses = await asyncio.gather(
            web.put(PATH, headers=previous, json=registration(mode="hidden")),
            web.put(PATH, headers=previous, json=registration(mode="full")),
        )
        assert sorted(item.status_code for item in responses) == [200, 409]
        saved = (await web.get(PATH)).json()
        revision = {"X-Binding-Revision": saved["revision"]}
        assert (await web.delete(PATH, headers=revision)).status_code == 204
        assert (await web.delete(PATH, headers=revision)).status_code == 204
        assert (await web.put(PATH, headers=revision, json=registration())).status_code == 409
        assert (await web.get(PATH)).json()["binding"] is None


async def test_concurrent_preview_and_category_changes_share_one_revision(app: FastAPI) -> None:
    async with browser(app) as web:
        body = registration()
        original = await bind(web, body)
        revision = {"X-Binding-Revision": original["revision"]}
        responses = await asyncio.gather(
            web.put(PATH, headers=revision, json=body | {"mode": "full"}),
            web.put(PATH, headers=revision, json=body | {"events": ORDINARY | {"message": False}}),
        )
        assert sorted(item.status_code for item in responses) == [200, 409]
        saved = (await web.get(PATH)).json()
        assert saved == next(item.json() for item in responses if item.status_code == 200)
        assert saved["binding"]["binding_id"] == original["binding"]["binding_id"]
        assert (saved["binding"]["mode"] == "full") == saved["binding"]["events"]["message"]


async def test_another_live_session_cannot_claim_subscription(
    app: FastAPI, api: httpx.AsyncClient, users: tuple[Session, Session], database: Database
) -> None:
    alice, _ = users
    await put(api, alice)
    async with browser(app, "private_alice") as left, browser(app, "private_boris") as right:
        body = registration()
        saved = await bind(left, body)
        rejected = await right.put(PATH, json=body, headers=INITIAL)
        assert rejected.status_code == 409 and rejected.json() == {"code": "binding_conflict"}
        assert (await left.get(PATH)).json() == saved
        assert (await right.get(PATH)).json()["binding"] is None
        async with database() as db:
            assert set(await db.scalars(text("SELECT channel FROM push_devices"))) == {
                "apns",
                "web",
            }
        sid = left.headers["X-Session-Id"]
        assert (await left.delete(f"sessions/{sid}")).status_code == 204
        # Simulate the gap until the session.revoked event arrives. Identity
        # must authorize reassignment even while the old row is still present.
        moved = await bind(right, body)
        assert moved["binding"]["binding_id"] != saved["binding"]["binding_id"]


async def test_calls_only_requires_explicit_pilot(app):
    async with browser(app) as web:
        status = (await web.get(PATH)).json()
        assert status["supports_events"] and not status["incoming_call_available"]
        response = await web.put(
            PATH, headers=INITIAL, json=registration() | {"events": CALLS_ONLY}
        )
        assert response.status_code == 409 and response.json() == {
            "code": "incoming_call_unavailable"
        }


@pytest.mark.parametrize("registration_keys", ["calls"], indirect=True)
async def test_old_browser_cannot_extend_consent_to_a_new_address(app, database):
    async with browser(app) as web:
        body = registration()
        calls = await bind(web, body | {"events": CALLS_ONLY})
        assert calls["incoming_call_available"] and calls["binding"]["events"] == CALLS_ONLY
        old_client = await bind(web, body | {"mode": "full"}, calls["revision"])
        assert old_client["binding"]["events"] == CALLS_ONLY
        stale_key = body | {"key_id": "retired"}
        previous = {"X-Binding-Revision": old_client["revision"]}
        rejected = await web.put(PATH, headers=previous, json=stale_key)
        assert rejected.status_code == 409 and rejected.json()["code"] == "vapid_key_changed"
        new = await bind(web, registration(), old_client["revision"])
        assert new["binding"]["events"] == ORDINARY
        assert new["binding"]["binding_id"] != old_client["binding"]["binding_id"]
        async with database() as db:
            assert await db.scalar(text("SELECT web_call_since IS NULL FROM push_devices"))
