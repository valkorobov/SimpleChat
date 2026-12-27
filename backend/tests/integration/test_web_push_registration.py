"""A browser's push credentials and opt-in belong to a single live Web session."""

import asyncio
import base64
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from simplechat.bootstrap.notifications import RemoteAccess
from simplechat.bootstrap.settings import Settings
from simplechat.notifications.application.web import WebPolicy, WebSubscription
from simplechat.notifications.infrastructure.persistence import (
    PushDevice,
    PushJob,
    WebPushState,
    decrypt_subscription,
    schedule,
)
from simplechat.notifications.infrastructure.webpush import WebPush
from simplechat.notifications.infrastructure.worker import Database
from tests.integration import test_notifications
from tests.integration.test_api import Session, auth
from tests.integration.test_notifications import DEVICE, TOKEN, put
from tests.integration.web_push import CALLS_ONLY, ORDINARY, PATH, bind, browser, registration

pytestmark = pytest.mark.integration
api = test_notifications.api
admin = test_notifications.admin
users = test_notifications.users
provider = test_notifications.provider
database = test_notifications.database
INITIAL = {"X-Binding-Revision": "initial"}


@pytest.fixture(autouse=True)
async def channel(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[WebPush]:
    # The APNs provider fixture pauses both workers. Prevent external requests regardless.
    def unexpected(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Unexpected external delivery")

    sender = WebPush(
        subject="mailto:operator@chat.test",
        key_id="current",
        keys={"current": ec.generate_private_key(ec.SECP256R1())},
        enabled_since=datetime.now(UTC),
        transport=httpx.MockTransport(unexpected),
    )
    monkeypatch.setattr(WebPush, "from_env", staticmethod(lambda: sender))
    try:
        yield sender
    finally:
        await sender.close()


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
        access = RemoteAccess()
        assert not await access.allowed(account, sid)
        assert await access.allowed(account, sid, client="web")
        assert not await access.allowed(account, sid, generation=9999, client="web")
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


async def test_binding_retry_preview_and_key_changes(
    app: FastAPI,
    database: Database,
    settings: Settings,
    channel: WebPush,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SIMPLECHAT_WEB_CALL_PUSH", raising=False)
    body = registration()
    async with browser(app) as web:
        first = await bind(web, body)
        identifier = UUID(first["binding"]["binding_id"])
        assert first == {
            "available": True,
            "supports_events": True,
            "incoming_call_available": False,
            "revision": str(UUID(first["revision"])),
            "vapid": {"key_id": "current", "public_key": channel.policy.public_key},
            "binding": {
                "binding_id": str(identifier),
                "key_id": "current",
                "mode": "hidden",
                "events": ORDINARY,
            },
        }
        async with database.begin() as db:
            device = await db.get(PushDevice, identifier)
            assert device.channel == "web"
            assert device.preview_version is None and device.preview_public_key is None
            data = body["subscription"]
            subscription = WebSubscription(data["endpoint"], **data["keys"])
            assert device.digest == subscription.digest()
            assert (
                decrypt_subscription(AESGCM(settings.push_key), identifier, device.ciphertext)
                == subscription
            )
            for value in [data["endpoint"], *data["keys"].values()]:
                assert value.encode() not in device.ciphertext
            await schedule(db, device.account_id, device.bound_at, event_id=42, allow_web=True)
            job_id = (await db.scalars(select(PushJob.id))).one()
        # A lost response must not make an old, possibly superseded action authoritative.
        conflict = await web.put(PATH, headers=INITIAL, json=body)
        assert conflict.status_code == 409 and conflict.json() == {"code": "binding_conflict"}
        assert (await web.get(PATH)).json() == first
        assert await bind(web, body, first["revision"]) == first
        full = await bind(web, body | {"mode": "full"}, first["revision"])
        assert full["binding"] == first["binding"] | {"mode": "full"}
        assert full["revision"] != first["revision"]
        async with database() as db:
            assert (await db.get(PushDevice, identifier)).bound_at == device.bound_at
            assert await db.get(PushJob, job_id) is not None
        replacement = await bind(web, registration(), full["revision"])
        assert replacement["binding"]["binding_id"] != str(identifier)
        async with database() as db:
            assert await db.get(PushDevice, identifier) is None
            assert await db.get(PushJob, job_id) is None
        changed = await bind(web, registration(data["endpoint"] + "2"), replacement["revision"])
        assert changed["binding"]["binding_id"] != replacement["binding"]["binding_id"]
        assert (
            await web.delete(PATH, headers={"X-Binding-Revision": full["revision"]})
        ).status_code == 409
        assert (await web.get(PATH)).json() == changed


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


async def test_vapid_rotation_and_disabled_cleanup(app: FastAPI, channel: WebPush) -> None:
    async with browser(app) as web:
        body = registration()
        first = await bind(web, body)
        channel.policy = replace(channel.policy, key_id="rotated")
        status = (await web.get(PATH)).json()
        assert status["vapid"]["key_id"] == "rotated" and status["binding"] == first["binding"]
        updated = await bind(web, body | {"mode": "full"}, first["revision"])
        revision = {"X-Binding-Revision": updated["revision"]}
        stale = await web.put(PATH, headers=revision, json=registration())
        assert stale.status_code == 409 and stale.json() == {"code": "vapid_key_changed"}
        channel.policy = replace(channel.policy, accounts=frozenset({uuid4()}))
        assert not (await web.get(PATH)).json()["available"]
        assert (await web.put(PATH, headers=revision, json=body)).status_code == 503
        channel.policy = WebPolicy()
        result = (await web.get(PATH)).json()
        assert result == updated | {
            "available": False,
            "vapid": None,
            "incoming_call_available": False,
        }
        unavailable = await web.put(PATH, headers=revision, json=body)
        assert unavailable.status_code == 503 and unavailable.json() == {"code": "push_unavailable"}
        assert (await web.delete(PATH, headers=revision)).status_code == 204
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
            assert set(await db.scalars(select(PushDevice.channel))) == {"apns", "web"}
        sid = left.headers["X-Session-Id"]
        assert (await left.delete(f"sessions/{sid}")).status_code == 204
        async with database() as db:
            assert await db.get(WebPushState, UUID(sid)) is None
            assert await db.scalar(select(func.count()).select_from(PushDevice)) == 1
        moved = await bind(right, body)
        assert moved["binding"]["binding_id"] != saved["binding"]["binding_id"]


async def test_calls_only_old_client_and_roll_back(
    app: FastAPI, database: Database, channel: WebPush, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = registration()
    calls = body | {"events": CALLS_ONLY}
    monkeypatch.delenv("SIMPLECHAT_WEB_CALL_PUSH", raising=False)
    async with browser(app) as web:
        status = (await web.get(PATH)).json()
        assert status["supports_events"] and not status["incoming_call_available"]
        response = await web.put(PATH, headers=INITIAL, json=calls)
        assert response.status_code == 409 and response.json() == {
            "code": "incoming_call_unavailable"
        }
        monkeypatch.setenv("SIMPLECHAT_WEB_CALL_PUSH", "1")
        monkeypatch.setenv("SIMPLECHAT_CALLS", "0")
        assert not (await web.get(PATH)).json()["incoming_call_available"]
        monkeypatch.setenv("SIMPLECHAT_CALLS", "1")
        monkeypatch.setenv("SIMPLECHAT_CALLS_ACCOUNTS", str(uuid4()))
        assert not (await web.get(PATH)).json()["incoming_call_available"]
        assert (await web.put(PATH, headers=INITIAL, json=calls)).status_code == 409
        monkeypatch.delenv("SIMPLECHAT_CALLS_ACCOUNTS")
        allowed = channel.policy
        channel.policy = replace(allowed, accounts=frozenset({uuid4()}))
        assert not (await web.get(PATH)).json()["incoming_call_available"]
        channel.policy = allowed
        first = await bind(web, calls)
        assert first["incoming_call_available"] and first["binding"]["events"] == CALLS_ONLY
        device_id = UUID(first["binding"]["binding_id"])
        async with database() as db:
            original = await db.get(PushDevice, device_id)
            assert original.web_call_since is not None
        old_client = await bind(web, body | {"mode": "full"}, first["revision"])
        assert old_client["binding"]["events"] == CALLS_ONLY
        monkeypatch.setenv("SIMPLECHAT_WEB_CALL_PUSH", "0")
        assert (await web.get(PATH)).json() == old_client | {"incoming_call_available": False}
        both = CALLS_ONLY | {"message": True}
        changed = await bind(web, body | {"events": both}, old_client["revision"])
        assert not changed["incoming_call_available"] and changed["binding"]["events"] == both
        async with database() as db:
            device = await db.get(PushDevice, device_id)
            assert device.web_call_since == original.web_call_since
            assert device.bound_at == original.bound_at and device.ciphertext == original.ciphertext
        disabled = await bind(web, body | {"events": ORDINARY}, changed["revision"])
        assert disabled["binding"]["events"] == ORDINARY
        assert disabled["revision"] != changed["revision"]
        async with database() as db:
            assert (await db.get(PushDevice, device_id)).web_call_since is None
        monkeypatch.setenv("SIMPLECHAT_WEB_CALL_PUSH", "1")
        enabled = await bind(web, calls, disabled["revision"])
        async with database() as db:
            assert (await db.get(PushDevice, device_id)).web_call_since > original.web_call_since
        # A fresh address submitted by an old browser never inherits call consent.
        new = await bind(web, registration(), enabled["revision"])
        assert new["binding"]["events"] == ORDINARY
        assert new["binding"]["binding_id"] != str(device_id)


async def test_event_selection_cancels_only_matching_jobs_and_fences_old_commands(
    app: FastAPI, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIMPLECHAT_WEB_CALL_PUSH", "1")
    monkeypatch.setenv("SIMPLECHAT_CALLS", "1")
    monkeypatch.delenv("SIMPLECHAT_CALLS_ACCOUNTS", raising=False)
    body = registration()
    async with browser(app) as web:
        first = await bind(web, body)
        device_id = UUID(first["binding"]["binding_id"])
        async with database.begin() as db:
            original = await db.get(PushDevice, device_id)
            owner, created = original.account_id, original.bound_at
            await schedule(
                db, owner, created, message_id=uuid4(), membership_id=uuid4(), allow_web=True
            )
            await schedule(
                db, owner, created, membership_id=uuid4(), membership_seq=3, allow_web=True
            )
            await schedule(db, owner, created, event_id=42, allow_web=True)
            assert await db.scalar(select(func.count()).select_from(PushJob)) == 3
        selected = CALLS_ONLY | {"security": True}
        change = await bind(web, body | {"events": selected}, first["revision"])
        assert change["binding"] == first["binding"] | {"events": selected}
        assert change["revision"] != first["revision"]
        stale = await web.put(
            PATH, headers={"X-Binding-Revision": first["revision"]}, json=body | {"mode": "full"}
        )
        assert stale.status_code == 409 and stale.json() == {"code": "binding_conflict"}
        security_only = selected | {"incoming_call": False}
        off = await bind(web, body | {"events": security_only}, change["revision"])
        assert off["binding"]["events"] == security_only
        async with database.begin() as db:
            assert list(await db.scalars(select(PushJob.event_id))) == [42]
            await schedule(
                db, owner, created, message_id=uuid4(), membership_id=uuid4(), allow_web=True
            )
            await schedule(
                db, owner, created, membership_id=uuid4(), membership_seq=4, allow_web=True
            )
            assert list(await db.scalars(select(PushJob.event_id))) == [42]
        enabled = await bind(web, body | {"events": ORDINARY}, off["revision"])
        async with database.begin() as db:
            device = await db.get(PushDevice, device_id)
            assert device.web_security_since == original.bound_at
            assert device.web_message_since > created
            await schedule(
                db, owner, created, message_id=uuid4(), membership_id=uuid4(), allow_web=True
            )
            await schedule(
                db, owner, created, membership_id=uuid4(), membership_seq=5, allow_web=True
            )
            assert list(await db.scalars(select(PushJob.event_id))) == [42]
            await schedule(
                db,
                owner,
                device.web_message_since,
                message_id=uuid4(),
                membership_id=uuid4(),
                allow_web=True,
            )
            await schedule(
                db,
                owner,
                device.web_membership_since,
                membership_id=uuid4(),
                membership_seq=6,
                allow_web=True,
            )
            assert await db.scalar(select(func.count()).select_from(PushJob)) == 3
        await bind(web, body | {"events": CALLS_ONLY}, enabled["revision"])
        async with database.begin() as db:
            await schedule(db, owner, created, event_id=43, allow_web=True)
            assert await db.scalar(select(func.count()).select_from(PushJob)) == 0
