import asyncio
import os
from contextlib import asynccontextmanager
from threading import Event
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch
from uuid import UUID

from simplechat.bootstrap.limits import BucketSet, RateLimited, RequestLimits, SendAdmission
from simplechat.shared.errors import AppError


class TestRequestLimits(TestCase):
    def test_refill_and_retry_after(self) -> None:
        now = 0.0
        buckets = BucketSet(2, lambda: now)
        buckets.charge(b"a")
        buckets.charge(b"a")
        now = 0.25
        with self.assertRaises(RateLimited) as denied:
            buckets.charge(b"a")
        self.assertEqual(denied.exception.retry_after, 30)
        now = 30.0
        buckets.charge(b"a")
        with self.assertRaises(RateLimited):
            buckets.charge(b"a")
        now = 3600.0
        buckets.charge(b"a")
        buckets.charge(b"a")
        with self.assertRaises(RateLimited):
            buckets.charge(b"a")

    def test_bounded_key_count_and_independent_routes(self) -> None:
        with patch.dict(os.environ, SIMPLECHAT_LOGIN_PER_MINUTE="1"):
            limits = RequestLimits(lambda: 0.0)
        limits.check_peer("POST", "/v1/sessions", "proxy")
        with self.assertRaises(RateLimited):
            limits.check_peer("POST", "/v1/sessions", "proxy")
        limits.check_peer("POST", "/v1/sessions", "proxy2")
        limits.check_peer("POST", "/v1/sessions/refresh", "proxy")
        limits.check_peer("POST", "/v1/registrations", "proxy")
        for i in range(3000):
            limits.check_peer("POST", "/v1/sessions", str(i))
        self.assertEqual(len(limits.logins.entries), 2048)

    def test_lookup_limit_is_per_actor_independent_of_requested_name(self) -> None:
        with patch.dict(os.environ, SIMPLECHAT_ACCOUNT_LOOKUP_PER_MINUTE="1"):
            limits = RequestLimits(lambda: 0.0)
        limits.check_account("/v1/profiles/by-username/alice", UUID(int=1))
        limits.check_account("/v1/profiles/by-username/alice", UUID(int=2))
        with self.assertRaises(RateLimited):
            limits.check_account("/v1/profiles/by-username/boris", UUID(int=1))
        limits.check_account("/v1/me", UUID(int=1))
        self.assertEqual(
            set(limits.account_lookups.entries), {UUID(int=1).bytes, UUID(int=2).bytes}
        )


class TestAdmission(IsolatedAsyncioTestCase):
    async def test_send_admission_bounds_and_releases_waiters(self) -> None:
        gate = SendAdmission(1)
        enter = asynccontextmanager(gate.enter)
        admitted = asyncio.Event()

        async def send() -> None:
            async with enter():
                admitted.set()

        async with enter():
            pending = [asyncio.create_task(send()) for _ in range(128)]
            await asyncio.sleep(0)
            self.assertFalse(admitted.is_set())
            with self.assertRaises(AppError) as rejected:
                await send()
            self.assertEqual(rejected.exception.status, 503)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            self.assertEqual(gate.waiting, 0)
            with patch("asyncio.timeout", return_value=asyncio.timeout(0)):
                with self.assertRaises(AppError) as expired:
                    await send()
                self.assertEqual(expired.exception.code, "service_unavailable")
            self.assertEqual(gate.waiting, 0)
        with self.assertRaises(RuntimeError):
            async with enter():
                raise RuntimeError("interrupted write")
        async with asyncio.timeout(1):
            await send()
        self.assertTrue(admitted.is_set())

    async def test_waiting_send_rechecks_auth_and_does_not_block_reads(self) -> None:
        from httpx import ASGITransport, AsyncClient

        from simplechat.bootstrap.directory import RemoteSessions
        from simplechat.bootstrap.settings import Settings
        from simplechat.main import create_app

        with patch.dict(
            os.environ,
            SIMPLECHAT_CHAT_SEND_CONCURRENCY="1",
            SIMPLECHAT_DATABASE_URL="postgresql+asyncpg://localhost/unused",
        ):
            app = create_app(Settings.from_env("chat"))
        start = asyncio.Event()
        proceed = asyncio.Event()
        attempts = 0

        async def resolve(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                start.set()
                await proceed.wait()
            raise AppError("unauthorized", 401)

        path = f"/v1/chats/{UUID(int=1)}/messages"
        headers = {
            "X-SimpleChat-Client": "ios",
            "Authorization": "Bearer " + "x" * 43,
            "X-Session-Id": str(UUID(int=2)),
            "X-Membership-Id": str(UUID(int=3)),
        }
        payload = {"kind": "text", "text": "test", "client_message_id": str(UUID(int=4))}
        with patch.object(RemoteSessions, "resolve", resolve):
            async with (
                AsyncClient(
                    transport=ASGITransport(app=app), base_url="https://chat.test", headers=headers
                ) as client,
                asyncio.timeout(3),
                asyncio.TaskGroup() as tasks,
            ):
                first = tasks.create_task(client.post(path, json=payload))
                await start.wait()
                second = tasks.create_task(client.post(path, json=payload))
                await asyncio.sleep(0)
                self.assertEqual(attempts, 1)
                self.assertEqual((await client.get(path)).status_code, 401)
                self.assertEqual(attempts, 2)
                proceed.set()
        self.assertEqual(attempts, 3)
        self.assertEqual([task.result().status_code for task in (first, second)], [401, 401])

    async def test_forwarded_headers_do_not_change_limits(self) -> None:
        from httpx import ASGITransport, AsyncClient

        from simplechat.bootstrap.settings import Settings
        from simplechat.main import create_app

        with patch.dict(os.environ, SIMPLECHAT_REGISTRATION_PER_MINUTE="1"):
            app = create_app(
                Settings("postgresql+asyncpg://localhost/unused", bytes(32), "identity")
            )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://chat.test") as c:
            # Failed validation avoids touching the database.
            path = "/v1/registrations"
            headers = {"Content-Type": "application/json", "X-Forwarded-For": "192.0.2.1"}
            first = await c.post(path, headers=headers, content=b"{")
            self.assertEqual(first.status_code, 422)
            headers["X-Forwarded-For"] = "192.0.2.2"
            rejected = await c.post(path, headers=headers, content=b"{")
            self.assertEqual(rejected.status_code, 429)
            self.assertEqual(rejected.json(), {"code": "rate_limited"})
            self.assertTrue(1 <= int(rejected.headers["Retry-After"]) <= 60)
            for response in (first, rejected):
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")

    async def test_privacy_headers_preserve_streaming_and_both_session_cookies(self) -> None:
        from simplechat.main import PrivateResponses

        cookies = [(b"set-cookie", b"access=test"), (b"set-cookie", b"refresh=test")]
        receive = AsyncMock()
        send = AsyncMock()

        async def handler(scope, next_receive, next_send):
            self.assertIs(next_receive, receive)
            await next_send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [*cookies, (b"cache-control", b"public")],
                }
            )
            await next_send({"type": "http.response.body", "body": b"one", "more_body": True})
            self.assertEqual(send.await_count, 2)
            await next_send({"type": "http.response.body", "body": b"two"})

        app = PrivateResponses(handler, RequestLimits())
        await app({"type": "http", "method": "POST", "path": "/v1/sessions"}, receive, send)
        start, first, last = (call.args[0] for call in send.await_args_list)
        self.assertCountEqual(
            start["headers"],
            [*cookies, (b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff")],
        )
        self.assertEqual(first, {"type": "http.response.body", "body": b"one", "more_body": True})
        self.assertEqual(last, {"type": "http.response.body", "body": b"two"})

    async def test_websocket_and_lifespan_pass_through_unchanged(self) -> None:
        from simplechat.main import PrivateResponses

        for protocol in ("websocket", "lifespan"):
            scope = {"type": protocol}
            handler, receive, send = AsyncMock(), AsyncMock(), AsyncMock()
            await PrivateResponses(handler, RequestLimits())(scope, receive, send)
            handler.assert_awaited_once_with(scope, receive, send)

    async def test_cancelled_hash_keeps_slot_until_worker_finishes(self) -> None:
        from simplechat.identity.infrastructure.integrations import _PasswordPool
        from simplechat.shared.errors import AppError

        pool = _PasswordPool(1)
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()

        def slow() -> None:
            loop.call_soon_threadsafe(started.set)
            release.wait(timeout=5)

        queued = []
        try:
            active = asyncio.create_task(pool.run(slow))
            await asyncio.wait_for(started.wait(), timeout=2)
            active.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await active
            queued = [asyncio.create_task(pool.run(lambda: True)) for _ in range(3)]
            await asyncio.sleep(0)
            with self.assertRaises(AppError) as denied:
                await pool.run(lambda: False)
            self.assertEqual(denied.exception.status, 429)
            release.set()
            self.assertEqual(await asyncio.gather(*queued), [True] * 3)
            self.assertTrue(await pool.run(lambda: True))
        finally:
            release.set()
            pool.executor.shutdown(wait=True, cancel_futures=True)


async def test_thresholds_delay_only_the_affected_requests() -> None:
    from unittest.mock import patch

    now = [0.0]
    limits = RequestLimits(lambda: now[0], failure_threshold=2, social_limit=1)
    with patch("simplechat.bootstrap.limits.asyncio.sleep") as delay:
        await limits.failed("private_name")
        await limits.failed("other_name")
        await limits.check_social("local")
        delay.assert_not_called()
        await limits.failed("PRIVATE_NAME")
        await limits.check_social("local")
        assert delay.await_count == 2
        now[0] = 3601
        await limits.failed("private_name")
        await limits.check_social("local")
        assert delay.await_count == 2
