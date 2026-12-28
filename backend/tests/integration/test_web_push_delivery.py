"""From the public registration and a real inbox transaction to a local push service."""

import asyncio
import base64
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from uuid import UUID, uuid4

import http_ece
import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sqlalchemy import select, text

from simplechat.bootstrap import notifications, observability, replay
from simplechat.bootstrap.transport import Event
from simplechat.notifications.application.web import WebPolicy
from simplechat.notifications.infrastructure.persistence import PushJob
from simplechat.notifications.infrastructure.webpush import WebPush
from simplechat.notifications.infrastructure.worker import claim, deliver, worker
from simplechat.shared import telemetry
from tests.integration import test_notifications, test_voip
from tests.integration.test_api import PASSWORD, open_direct, send_for_read
from tests.integration.test_groups import account, group, join, membership
from tests.integration.test_notifications import put
from tests.integration.web_push import CALLS_ONLY, ORDINARY, PATH, bind, browser, registration

pytestmark = pytest.mark.integration
api = test_notifications.api
admin = test_notifications.admin
users = test_notifications.users
provider = test_notifications.provider
database = test_notifications.database


class Service:
    def __init__(self) -> None:
        self.browser_key = ec.generate_private_key(ec.SECP256R1())
        self.body = registration()
        public = self.browser_key.public_key().public_bytes(
            Encoding.X962, PublicFormat.UncompressedPoint
        )
        keys = self.body["subscription"]["keys"]
        keys["p256dh"] = base64.urlsafe_b64encode(public).decode().rstrip("=")
        self.auth = base64.urlsafe_b64decode(keys["auth"] + "==")
        self.web = WebPush(
            subject="mailto:operator@example.org",
            keys={"current": ec.generate_private_key(ec.SECP256R1())},
            key_id="current",
            enabled_since=datetime.now(UTC) - timedelta(minutes=5),
            transport=httpx.MockTransport(self.respond),
        )
        self.messages = []
        self.ttls = []
        self.status = 201
        self.arrived = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def respond(self, request: httpx.Request) -> httpx.Response:
        self.ttls.append(int(request.headers["ttl"]))
        self.messages.append(
            json.loads(
                http_ece.decrypt(
                    request.content,
                    version="aes128gcm",
                    private_key=self.browser_key,
                    auth_secret=self.auth,
                )
            )
        )
        self.arrived.set()
        await self.release.wait()
        if self.status == 0:
            raise RuntimeError("sensitive provider diagnostics")
        return httpx.Response(self.status, headers={"Retry-After": "30"})

    async def process(self, database, settings, channel="web", apns=None):
        lease = await claim(database, channel)
        assert lease is not None
        await deliver(
            database,
            apns or self.web,
            AESGCM(settings.push_key),
            lease,
            notifications.RemoteAccess(),
        )
        return lease


@pytest.fixture(autouse=True)
async def service(monkeypatch):
    async def local(host):
        return "192.0.2.1"

    service = Service()
    monkeypatch.setattr("simplechat.notifications.infrastructure.webpush._destination", local)
    monkeypatch.setattr(WebPush, "from_env", staticmethod(lambda: service.web))
    try:
        yield service
    finally:
        await service.web.close()


async def test_real_encrypted_message_membership_and_login(
    app, api, users, admin, database, settings, service, provider
):
    alice, boris = users
    owner = await group(api, alice)
    peer = await join(api, alice, owner, boris)
    async with browser(app, "private_boris") as tab:
        state = await bind(tab, service.body)
        await put(api, boris)  # Legacy iOS does not receive membership alerts.
        await join(api, alice, owner, admin)
        assert await claim(database) is None
        lease = await service.process(database, settings)
        assert service.messages == [
            {
                "v": 1,
                "binding_id": state["binding"]["binding_id"],
                "job_id": str(lease.job_id),
                "revision": state["revision"],
                "kind": "membership",
                "chat_id": owner["chat_id"],
                "membership_id": peer["membership_id"],
            }
        ]
        state = await bind(tab, service.body | {"mode": "full"}, state["revision"])
        # A rotated current key does not change the key chosen for this registration.
        service.web.policy = replace(service.web.policy, key_id="next")
        await send_for_read(api, alice, owner)
        await service.process(database, settings, "apns", provider.apns)
        assert len(provider.requests) == 1
        await service.process(database, settings)
        message = service.messages[-1]
        assert message["kind"] == "message" and message["title"] == owner["title"]
        assert (
            message["revision"] == state["revision"]
            and message["membership_id"] == peer["membership_id"]
        )
        assert "Сообщение" in message["body"] and "aps" not in message
        (
            await api.post("sessions", json={"login": "private_boris", "password": PASSWORD})
        ).raise_for_status()
        await service.process(database, settings)
        login = service.messages[-1]
        assert login["kind"] == "security" and login["login"] and login["event_id"] > 0
        assert "membership_id" not in login and "chat_id" not in login
        assert await claim(database, "web") is None


async def test_only_newly_queued_channels_wake_after_commit(
    app, api, users, database, service, monkeypatch
):
    alice, boris = users
    async with browser(app, "private_boris") as tab:
        await bind(tab, service.body)
        await put(api, boris)
        ready = {"apns": asyncio.Event(), "web": asyncio.Event()}
        event = Event(
            uuid4(),
            notifications.COMMANDS,
            UUID(account(boris)),
            "push.security",
            {"security_event_id": 42},
            datetime.now(UTC),
        )
        handle = notifications.handle

        async def rollback(*args, **kwargs):
            assert await handle(*args, **kwargs) == {"apns", "web"}
            assert not any(signal.is_set() for signal in ready.values())
            raise RuntimeError("abort")

        with monkeypatch.context() as patch:
            patch.setattr(notifications, "handle", rollback)
            with pytest.raises(RuntimeError, match="abort"):
                await notifications._accept(database, service.web.policy, ready, event)
        await notifications._accept(
            database,
            service.web.policy,
            ready,
            replace(event, key=UUID(account(alice)), event_id=uuid4()),
        )
        assert not any(signal.is_set() for signal in ready.values())
        await notifications._accept(database, WebPolicy(), ready, event)
        assert ready["apns"].is_set() and not ready["web"].is_set()
        ready["apns"].clear()
        await notifications._accept(database, service.web.policy, ready, event)
        assert not any(signal.is_set() for signal in ready.values())
        # A distinct event but the same job. Only the Web row can still be inserted.
        await notifications._accept(
            database, service.web.policy, ready, replace(event, event_id=uuid4())
        )
        assert ready["web"].is_set() and not ready["apns"].is_set()


async def test_web_failure_does_not_block_apns_or_pushkit(
    app, api, users, database, settings, service, provider, caplog, monkeypatch
):
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    async with browser(app, "private_boris") as tab:
        await bind(tab, service.body)
        await put(api, boris)
        await test_voip.bind(api, boris)
        await send_for_read(api, alice, chat)
        service.status = 0
        service.release.clear()
        # Run both worker pools instead of the deterministic single-attempt helper.
        monkeypatch.setattr(notifications, "worker", worker)
        finished = {
            pair: asyncio.Event()
            for pair in [("apns", "accepted"), ("web", "retry"), ("web", "accepted")]
        }
        attempts = Mock()
        attempts.record.side_effect = lambda _, labels: finished[
            labels["channel"], labels["result"]
        ].set()
        monkeypatch.setattr(telemetry.metrics, "push_attempt", attempts)
        async with asyncio.timeout(8):
            async with notifications.running(
                database, provider.apns, settings.push_key, service.web
            ):
                await service.arrived.wait()
                await finished["apns", "accepted"].wait()
                await test_voip.ring(test_voip.invite(boris))
                assert [r.headers["apns-push-type"] for r in provider.requests] == ["alert", "voip"]
                service.release.set()
                await finished["web", "retry"].wait()
                service.status = 201
                async with database.begin() as db:
                    assert await db.scalar(
                        text("SELECT last_error='provider_unavailable' FROM push_jobs")
                    )
                    await db.execute(text("UPDATE push_jobs SET available_at=now()"))
                await finished["web", "accepted"].wait()
        assert "sensitive provider diagnostics" not in caplog.text
        assert len(service.messages) == 2 and service.messages[0] == service.messages[1]


async def test_changed_mode_during_check_and_late_expired_response(
    app, api, users, database, settings, service, monkeypatch
):
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    async with browser(app, "private_boris") as tab:
        body = service.body | {"mode": "full"}
        state = await bind(tab, body)
        original = notifications.RemoteAccess.message
        checks = []

        async def change(*args, **kwargs):
            nonlocal state
            checks.append(kwargs["detailed"])
            result = await original(*args, **kwargs)
            if len(checks) == 1:
                state = await bind(tab, service.body, state["revision"])
            return result

        monkeypatch.setattr(notifications.RemoteAccess, "message", change)
        await send_for_read(api, alice, chat)
        service.status = 410
        service.release.clear()
        attempt = asyncio.create_task(service.process(database, settings))
        try:
            async with asyncio.timeout(5):
                await service.arrived.wait()
            assert checks == [True, False]
            [message] = service.messages
            assert message["revision"] == state["revision"]
            assert "title" not in message and "body" not in message
            newer = await bind(tab, body, state["revision"])
        finally:
            service.release.set()
            await attempt
        assert (await tab.get(PATH)).json() == newer
        await send_for_read(api, alice, chat)
        await service.process(database, settings)
        after = (await tab.get(PATH)).json()
        assert not after["binding"] and after["revision"] not in ("initial", newer["revision"])


async def test_disabled_category_during_delivery_and_stale_producer(
    app, api, users, database, settings, service, monkeypatch
):
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    async with browser(app, "private_boris") as tab:
        state = await bind(tab, service.body)
        await send_for_read(api, alice, chat)
        async with database() as db:
            job = (await db.scalars(select(PushJob))).one()
        original = notifications.RemoteAccess.message

        async def disable(*args, **kwargs):
            nonlocal state
            result = await original(*args, **kwargs)
            body = service.body | {"events": ORDINARY | {"message": False}}
            state = await bind(tab, body, state["revision"])
            return result

        with monkeypatch.context() as patch:
            patch.setattr(notifications.RemoteAccess, "message", disable)
            await service.process(database, settings)
        assert not service.messages and not state["binding"]["events"]["message"]
        await send_for_read(api, alice, chat)
        assert await claim(database, "web") is None

        await bind(tab, service.body | {"events": ORDINARY}, state["revision"])
        # An older producer can still enqueue the previous message after re-enabling.
        async with database.begin() as db:
            db.add(
                PushJob(
                    device_id=job.device_id,
                    message_id=job.message_id,
                    membership_id=job.membership_id,
                    created_at=job.created_at,
                )
            )
        await service.process(database, settings)
        assert not service.messages
        await send_for_read(api, alice, chat)
        await service.process(database, settings)
        assert [msg["kind"] for msg in service.messages] == ["message"]


async def test_calls_only_keeps_security_journal_and_skips_replayed_commands(
    app, api, users, cluster, database, service, monkeypatch
):
    _, boris = users
    monkeypatch.setenv("SIMPLECHAT_WEB_CALL_PUSH", "1")
    monkeypatch.setenv("SIMPLECHAT_CALLS", "1")
    monkeypatch.delenv("SIMPLECHAT_CALLS_ACCOUNTS", raising=False)
    monkeypatch.setattr(
        replay, "database_url", lambda: cluster.config("notifications").database_url
    )
    async with browser(app, "private_boris") as tab:
        state = await bind(tab, service.body | {"events": CALLS_ONLY})
        created = datetime.now(UTC)
        response = await api.post("sessions", json={"login": "private_boris", "password": PASSWORD})
        session_id = response.raise_for_status().json()["session_id"]
        login = (await tab.get("security/events")).raise_for_status().json()["items"][0]
        assert login["kind"] == "login" and login["session_id"] == session_id
        assert await claim(database, "web") is None
        event = Event(
            uuid4(),
            notifications.COMMANDS,
            UUID(account(boris)),
            "push.security",
            {"security_event_id": login["id"]},
            created,
        )
        await replay.apply("notifications.v1", event)
        assert await claim(database, "web") is None
        await bind(tab, service.body | {"events": ORDINARY}, state["revision"])
        await replay.apply("notifications.v1", event)
        await replay.apply("notifications.v1", replace(event, event_id=uuid4()))
        assert await claim(database, "web") is None


async def test_renew_after_call_push_rollback_retains_selected_ordinary_alerts(
    app, api, users, database, settings, service, monkeypatch
):
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    monkeypatch.setenv("SIMPLECHAT_WEB_CALL_PUSH", "1")
    monkeypatch.setenv("SIMPLECHAT_CALLS", "1")
    monkeypatch.delenv("SIMPLECHAT_CALLS_ACCOUNTS", raising=False)
    events = CALLS_ONLY | {"message": True}
    async with browser(app, "private_boris") as tab:
        before = await bind(tab, registration() | {"events": events})
        monkeypatch.setenv("SIMPLECHAT_WEB_CALL_PUSH", "0")
        after = await bind(tab, service.body | {"events": events}, before["revision"])
        assert not after["incoming_call_available"] and after["binding"]["events"] == events
        assert before["binding"]["binding_id"] != after["binding"]["binding_id"]
        await send_for_read(api, alice, chat)
        await service.process(database, settings)
        assert [msg["kind"] for msg in service.messages] == ["message"]
        (
            await api.post("sessions", json={"login": "private_boris", "password": PASSWORD})
        ).raise_for_status()
        assert await claim(database, "web") is None


async def test_retry_rechecks_membership_and_stale_session(
    app, api, users, database, settings, service, identity_engine
):
    alice, boris = users
    chat = await group(api, alice)
    await join(api, alice, chat, boris)
    async with browser(app, "private_boris") as tab:
        await bind(tab, service.body)
        async with identity_engine.begin() as db:
            await db.execute(text("UPDATE sessions SET access_expires_at=now() WHERE client='web'"))
        await send_for_read(api, alice, chat)
        service.status = 429
        await service.process(database, settings)
        async with database.begin() as db:
            assert await db.scalar(
                text("SELECT available_at>=now()+interval '30 seconds' FROM push_jobs")
            )
            await db.execute(text("UPDATE push_jobs SET available_at=now()"))
        path = f"chats/{chat['chat_id']}/members/{account(boris)}"
        (await api.delete(path, headers=membership(alice, chat))).raise_for_status()
        await join(api, alice, chat, boris)
        await service.process(database, settings)
        await send_for_read(api, alice, chat)
        async with identity_engine.begin() as db:
            await db.execute(text("UPDATE sessions SET revoked_at=now() WHERE client='web'"))
        await service.process(database, settings)
        assert len(service.messages) == 1
        assert await claim(database, "web") is None


async def test_replay_activation_cutoff_and_pilot(
    app, users, cluster, database, settings, service, monkeypatch
):
    _, boris = users
    async with browser(app, "private_boris") as tab:
        await bind(tab, service.body)
        monkeypatch.setattr(
            replay, "database_url", lambda: cluster.config("notifications").database_url
        )
        created = datetime.now(UTC)
        event = Event(
            uuid4(),
            notifications.COMMANDS,
            UUID(account(boris)),
            "push.security",
            {"security_event_id": 1},
            created,
        )
        service.web.policy = replace(
            service.web.policy, enabled_since=created + timedelta(seconds=1)
        )
        await replay.apply("notifications.v1", event)
        assert await claim(database, "web") is None
        service.web.policy = replace(
            service.web.policy, enabled_since=created, accounts=frozenset({uuid4()})
        )
        await replay.apply("notifications.v1", replace(event, event_id=uuid4()))
        assert await claim(database, "web") is None
        service.web.policy = replace(service.web.policy, accounts=frozenset({event.key}))
        fresh = replace(event, event_id=uuid4())
        await replay.apply("notifications.v1", fresh)
        # Re-evaluate the pilot at delivery, even for an already queued job.
        service.web.policy = replace(service.web.policy, accounts=frozenset({uuid4()}))
        await service.process(database, settings)
        assert not service.messages
        service.web.policy = replace(service.web.policy, accounts=None)
        await replay.apply("notifications.v1", fresh)
        assert await claim(database, "web") is None


async def test_mixed_prune_and_disabled_replica_preserve_other_workers(
    app, api, users, database, settings, service, identity_engine, monkeypatch
):
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    async with browser(app, "private_boris") as tab:
        await bind(tab, service.body)
        await put(api, boris)
        await test_voip.bind(api, boris)
        await send_for_read(api, alice, chat)
        monkeypatch.setattr(notifications, "PAGE", 1)
        async with notifications.running(database, None, settings.push_key):
            await notifications.prune(database)
        async with database() as db:
            assert await db.scalar(text("SELECT count(*) FROM push_jobs")) == 2
        async with identity_engine.begin() as db:
            await db.execute(
                text(
                    "UPDATE sessions SET last_user_activity_at=now()-interval '2160 hours' WHERE client='web'"
                )
            )
        await notifications.prune(database)
        async with database() as db:
            assert await db.scalar(text("SELECT count(*) FROM web_push_state")) == 0
            assert await db.scalar(text("SELECT count(*) FROM voip_devices")) == 1
            assert await db.scalar(text("SELECT count(*) FROM push_jobs")) == 1
        assert await claim(database, "web") is None and await claim(database) is not None


async def test_queue_metrics_exclude_leases_and_backoff_and_track_vapid_failures(
    app, api, users, database, settings, service, monkeypatch
):
    alice, boris = users
    chat = await open_direct(api, alice, boris)
    async with browser(app, "private_boris") as tab:
        await bind(tab, service.body)
        await put(api, boris)
        for _ in range(2):
            await send_for_read(api, alice, chat)
        assert await claim(database, "apns")
        # One APNs lease, one delayed retry, two due Web jobs. Leave part of a
        # minute on the jobs to verify a bounded TTL even for provider failures.
        service.web.policy = replace(
            service.web.policy, enabled_since=datetime.now(UTC) - timedelta(days=2)
        )
        async with database.begin() as db:
            await db.execute(
                text("""
                UPDATE push_jobs j SET available_at=now()+interval '20 seconds'
                FROM push_devices d WHERE j.device_id=d.id AND d.channel='apns' AND j.lease IS NULL
            """)
            )
            await db.execute(
                text("""
                UPDATE push_jobs j SET available_at=now()-interval '61 seconds',
                  created_at=now()-interval '24 hours'+interval '50 seconds'
                FROM push_devices d WHERE j.device_id=d.id AND d.channel='web'
            """)
            )
        ready, oldest, attempts = Mock(), Mock(), Mock()
        monkeypatch.setattr(telemetry.metrics, "push_ready", ready)
        monkeypatch.setattr(telemetry.metrics, "push_oldest", oldest)
        monkeypatch.setattr(telemetry.metrics, "push_attempt", attempts)
        done = asyncio.Event()
        oldest.set.side_effect = lambda value, labels: (
            done.set() if labels["channel"] == "web" else None
        )
        task = asyncio.create_task(observability._observe(database, "notifications"))
        try:
            async with asyncio.timeout(5):
                await done.wait()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        ready.set.assert_any_call(0, {"channel": "apns"})
        ready.set.assert_any_call(2, {"channel": "web"})
        assert oldest.set.call_args.args[0] >= 61
        service.status = 403
        await service.process(database, settings)
        assert 0 < service.ttls[0] <= 50
        assert attempts.record.call_args.args[1] == {"channel": "web", "result": "auth_error"}
        assert (await tab.get(PATH)).json()["binding"]
