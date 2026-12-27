"""An actual call through Realtime, Redis, Identity, Notifications and encrypted HTTP."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from simplechat.bootstrap.web_calls import Invitation, WebInvitations
from simplechat.shared.errors import AppError
from tests.integration import test_calls, test_notifications, test_web_push_delivery
from tests.integration.test_api import auth, open_direct, send_for_read
from tests.integration.test_calls import VIDEO, dial
from tests.integration.test_groups import account
from tests.integration.web_push import CALLS_ONLY, ORDINARY, PATH, bind, browser

api = test_calls.api
admin = test_calls.admin
users = test_calls.users
calls = test_calls.calls
database = test_notifications.database
provider = test_notifications.provider
service = test_web_push_delivery.service
pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def web_call_push(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_WEB_CALL_PUSH", "1")


async def start(api, users, video=False):
    a, b = users
    chat = await open_direct(api, a, b)
    await send_for_read(api, a, chat)
    data = dial(chat, str(uuid4()))
    if video:
        data["requested_media"] = "video"
    response = await api.post("calls", headers=auth(a) | VIDEO, json=data)
    return response.raise_for_status().json()["call"]


@pytest.mark.parametrize("video", [False, True])
async def test_ring_without_an_open_browser(app, api, users, service, video):
    headers = []

    async def record(request):
        headers.append(request.headers)
        return await service.respond(request)

    service.web.transport = httpx.MockTransport(record)
    async with browser(app, "private_boris") as tab:
        state = await bind(
            tab, service.body | {"events": CALLS_ONLY, "mode": "full" if video else "hidden"}
        )
    call = await start(api, users, video)
    await asyncio.wait_for(service.arrived.wait(), 5)
    assert len(service.messages) == 1
    data = service.messages[0]
    assert data["kind"] == "incoming_call" and data["v"] == 1
    assert data["call_id"] == call["call_id"]
    assert data["binding_id"] == state["binding"]["binding_id"]
    assert data["revision"] == state["revision"]
    assert data["requested_media"] == ("video" if video else "audio")
    assert datetime.fromisoformat(data["expires_at"]) == datetime.fromisoformat(call["expires_at"])
    assert headers[0]["urgency"] == "high" and 0 < service.ttls[0] <= 15
    assert not {"endpoint_id", "chat_id", "url", "token", "retry_token"} & data.keys()
    if video:
        assert data["title"] == "Входящий видеозвонок"
        assert data["body"] == users[0]["profile"]["display_name"]
    else:
        assert not {"body", "title"} & data.keys()


async def test_presented_web_session_does_not_silence_second_browser(app, api, users, service):
    async with browser(app, "private_boris") as one, browser(app, "private_boris") as two:
        body = service.body | {"events": CALLS_ONLY}
        await bind(one, body)
        second = await bind(
            two,
            body
            | {
                "subscription": {
                    **body["subscription"],
                    "endpoint": "https://fcm.googleapis.com/fcm/send/another",
                }
            },
        )
        call = await start(api, users)
        received = await one.post(
            f"calls/{call['call_id']}/presented", headers={"X-Call-Endpoint": str(uuid4())}
        )
        assert received.status_code == 204
        await asyncio.wait_for(service.arrived.wait(), 5)
        assert [p["binding_id"] for p in service.messages] == [second["binding"]["binding_id"]]


@pytest.mark.parametrize("previously_enabled", [False, True])
async def test_opt_in_after_start_does_not_replay_call(
    app, api, users, service, settings, database, monkeypatch, previously_enabled
):
    monkeypatch.setattr("simplechat.bootstrap.calls.Calls.dispatch", lambda *args: None)
    async with browser(app, "private_boris") as web:
        body = service.body | {"events": CALLS_ONLY}
        ordinary = service.body | {"events": ORDINARY}
        state = await bind(web, body if previously_enabled else ordinary)
        call = await start(api, users)
        if previously_enabled:
            state = await bind(web, ordinary, state["revision"])
        await bind(web, body, state["revision"])
        end = datetime.fromisoformat(call["expires_at"])
        pool = WebInvitations(database, service.web, settings.push_key)
        await pool.ring(
            Invitation(
                account_id=account(users[1]),
                call_id=call["call_id"],
                requested_media="audio",
                started_at=end - timedelta(seconds=30),
                expires_at=end,
            )
        )
        await asyncio.gather(*pool.pending)
        assert not service.messages


@pytest.mark.parametrize("status", [503, 410, 401, 429, "timeout"])
async def test_provider_failure_respects_deadline_and_binding(
    app, api, users, service, status, database, settings, monkeypatch
):
    # Drive the actual dispatch synchronously, including its response to a late 410.
    monkeypatch.setattr("simplechat.bootstrap.calls.Calls.dispatch", lambda *args: None)
    service.release.clear()

    async def respond(request):
        await service.respond(request)
        if status == "timeout":
            raise httpx.ReadTimeout("Result unknown")
        if status == 429:
            return httpx.Response(429, headers={"Retry-After": "30"})
        return httpx.Response(status if len(service.messages) == 1 else 201)

    service.web.transport = httpx.MockTransport(respond)
    async with browser(app, "private_boris") as web:
        body = service.body | {"events": CALLS_ONLY}
        state = await bind(web, body)
        call = await start(api, users)
        end = datetime.fromisoformat(call["expires_at"])
        invite = Invitation(
            account_id=account(users[1]),
            call_id=call["call_id"],
            requested_media="audio",
            started_at=end - timedelta(seconds=30),
            expires_at=datetime.now(UTC) + timedelta(seconds=6),
        )
        pool = WebInvitations(database, service.web, settings.push_key)
        await pool.ring(invite)
        await asyncio.wait_for(service.arrived.wait(), 5)
        if status == 410:
            state = await bind(web, body | {"mode": "full"}, state["revision"])
        service.release.set()
        await asyncio.gather(*pool.pending)
        if status == 503:
            assert len(service.messages) == 2
            assert service.messages[0] == service.messages[1]
        else:
            assert len(service.messages) == 1
        assert all(0 < ttl <= 6 for ttl in service.ttls)
        assert (await web.get(PATH)).json() == state


async def test_web_invitation_pool_rejects_late_invites_and_stops_cleanly(
    service, settings, database, monkeypatch
):
    monkeypatch.setattr("simplechat.bootstrap.web_calls.MAX_CALLS", 1)
    pool = WebInvitations(database, service.web, settings.push_key)
    now = datetime.now(UTC)
    invite = Invitation(
        account_id=uuid4(),
        call_id=uuid4(),
        requested_media="audio",
        started_at=now,
        expires_at=now + timedelta(seconds=30),
    )
    await pool.ring(invite.model_copy(update={"expires_at": now}))
    assert not pool.pending
    await pool.ring(invite)
    with pytest.raises(AppError) as error:
        await pool.ring(invite)
    assert error.value.status == 503
    await pool.close()
    assert not pool.pending and not service.messages
