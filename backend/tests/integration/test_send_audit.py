"""Reconcile lost sends against real Chat transactions and its delivery journal."""

from pathlib import Path
from time import perf_counter
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text

from simplechat.bootstrap.journal import ServiceJournal
from simplechat.shared.errors import AppError
from tests.integration import test_api
from tests.integration.test_api import auth, open_direct

pytestmark = pytest.mark.integration
LOAD_DIR = Path(__file__).resolve().parents[3] / "ops" / "load"
api, admin, users = test_api.api, test_api.admin, test_api.users


async def test_recover_before_and_after_commit(app, api, cluster, users, monkeypatch):
    monkeypatch.syspath_prepend(str(LOAD_DIR))
    from run import Load
    from send_audit import reconcile, replay

    alice, bob = users
    room = await open_direct(api, alice, bob)
    member = UUID(room["membership_id"])
    data = ([auth(alice)], [room["chat_id"]], [[0]], {(0, 0): member})
    server = httpx.ASGITransport(app=app)
    accepted = []

    async def lose_first_ack(request):
        response = await server.handle_async_request(request)
        if response.status_code == 201 and not accepted:
            await response.aread()
            accepted.append(response.json()["message_id"])
            raise httpx.ReadTimeout("Lost response after commit")
        return response

    original = ServiceJournal.append

    async def rollback(*args, **kwargs):
        await original(*args, **kwargs)
        raise AppError("service_unavailable", 503)

    async with (
        httpx.AsyncClient(
            base_url="https://chat.test",
            headers={"X-SimpleChat-Client": "ios"},
            transport=httpx.MockTransport(lose_first_ack),
        ) as client,
        cluster.engines["chat"].connect() as conn,
        cluster.engines["notifications"].connect() as notifications,
    ):
        db = (await conn.get_raw_connection()).driver_connection
        pushes = text("SELECT count(*) FROM service_inbox WHERE consumer='notifications.v1'")
        before = await notifications.scalar(pushes)
        load = Load(client, data, None, None)
        with monkeypatch.context() as patch:
            patch.setattr(ServiceJournal, "append", rollback)
            await load.send("private", 0, 0, perf_counter())
        await load.send("private", 1, 0, perf_counter())
        assert not load.accepted
        initial, found = await reconcile(load, db)
        assert initial["by_status"] == {"503 missing": 1, "ReadTimeout written_unconfirmed": 1}
        assert initial["pushes"] == 1
        assert str(found[load.sends[1].key]["id"]) == accepted[0]

        recovered = await replay(load, db, found)
        assert recovered["existing"] == recovered["created"] == 1
        assert recovered["database"]["written"] == recovered["database"]["pushes"] == 2
        conflict = await client.post(
            f"/v1/chats/{room['chat_id']}/messages",
            headers=auth(alice) | {"X-Membership-Id": str(member)},
            json=load.sends[1].body | {"text": "Changed payload"},
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "idempotency_conflict"
        assert await db.fetchval("SELECT last_event_seq FROM chats") == 2
        assert await db.fetchval("SELECT count(*) FROM messages") == 2
        assert await db.fetchval("SELECT count(*) FROM chat_events") == 2
        assert await notifications.scalar(pushes) - before == 2
        assert not load.accepted
        assert load.errors == {"expected_201_got_503": 1, "ReadTimeout": 1}
