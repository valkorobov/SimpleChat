from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import create_autospec
from uuid import UUID

from simplechat.identity.application.ports.outbound.security import SecurityRecorder
from simplechat.identity.application.ports.outbound.sessions import Secrets, SessionStore
from simplechat.identity.application.use_cases.sessions import SessionService
from simplechat.identity.domain.sessions import (
    ACCESS_TTL,
    INACTIVITY,
    RETRY_TTL,
    DeviceInfo,
    PriorOperation,
    Rotation,
    Session,
    rotation_policy,
)
from simplechat.shared.errors import AppError
from simplechat.shared.ports import Clock, Ids, UnitOfWork

NOW = datetime(2026, 12, 13, tzinfo=UTC)
SESSION_ID, ACCOUNT, OP_ID, OTHER = (UUID(int=i) for i in range(1, 5))
SESSION = Session(SESSION_ID, ACCOUNT, "web", 3, NOW, NOW + ACCESS_TTL, None, NOW)
OP = PriorOperation(OP_ID, NOW + RETRY_TTL, b"encrypted")
TICK = timedelta(microseconds=1)


class TestSessionPolicy(TestCase):
    def test_exact_access_inactivity_and_revocation_boundaries(self) -> None:
        self.assertTrue(SESSION.active(NOW + timedelta(minutes=30) - TICK))
        self.assertFalse(SESSION.active(NOW + timedelta(minutes=30)))
        self.assertTrue(SESSION.live(NOW + timedelta(days=90) - TICK))
        self.assertFalse(SESSION.live(NOW + timedelta(days=90)))
        self.assertFalse(replace(SESSION, revoked_at=NOW).live(NOW))

    def test_recover_lost_response_before_or_after_cookie_change(self) -> None:
        for generation in (2, 3):
            with self.subTest(generation=generation):
                self.assertEqual(
                    rotation_policy(3, generation, OP, OP_ID, NOW + timedelta(seconds=30) - TICK),
                    Rotation.RETRY,
                )
        self.assertEqual(rotation_policy(3, 1, OP, OP_ID, NOW), Rotation.REVOKE)

    def test_expired_operation_never_returns_stale_pair(self) -> None:
        later = NOW + timedelta(seconds=30)
        self.assertEqual(rotation_policy(3, 2, OP, OP_ID, later), Rotation.REVOKE)
        self.assertEqual(rotation_policy(3, 3, OP, OP_ID, later), Rotation.STALE)
        self.assertEqual(rotation_policy(3, 2, OP, OTHER, NOW), Rotation.REVOKE)
        self.assertEqual(rotation_policy(3, 3, OP, OTHER, NOW), Rotation.ISSUE)


class TestSessionService(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.uow = create_autospec(UnitOfWork, instance=True)
        self.uow.transaction.side_effect = lambda **kwargs: nullcontext()
        self.store = create_autospec(SessionStore, instance=True)
        self.store.requires_proof.return_value = False
        self.secrets = create_autospec(Secrets, instance=True)
        self.secrets.digest.return_value = b"digest"
        self.clock = create_autospec(Clock, instance=True)
        self.clock.now.return_value = NOW
        ids = create_autospec(Ids, instance=True)
        ids.new.return_value = SESSION_ID
        self.service = SessionService(self.uow, self.store, self.secrets, self.clock, ids)

    async def test_server_activity_only_for_valid_matching_sessions(self) -> None:
        self.store.access.return_value = SESSION
        self.clock.now.return_value = NOW + timedelta(minutes=2)
        await self.service.resolve("token", "web")
        with self.assertRaises(AppError):
            await self.service.resolve("token", "web", activity=True, expected_id=OTHER)
        with self.assertRaises(AppError):
            await self.service.resolve("token", "ios", activity=True)
        self.store.touch.assert_not_awaited()
        await self.service.resolve("token", "web", activity=True, expected_id=SESSION_ID)
        self.store.touch.assert_awaited_once_with(SESSION_ID, self.clock.now(), None)

    async def test_first_registration_only_is_unrestricted(self) -> None:
        device = DeviceInfo("iPhone", "iOS 27", "1.0", "192.0.2.1")
        for registration in (True, False):
            await self.service.create(ACCOUNT, "ios", device=device, registration=registration)
            session = self.store.create.await_args.args[0]
            self.assertEqual(session.device, device)
            self.assertEqual(session.created_at, NOW)
            self.assertEqual(
                session.restricted_until, None if registration else NOW + timedelta(days=1)
            )

    async def test_exact_restriction_boundary_and_hidden_network(self) -> None:
        security = create_autospec(SecurityRecorder, instance=True)
        self.service.security = security
        current = replace(SESSION, created_at=NOW - timedelta(hours=24), restricted_until=NOW)
        other = replace(
            SESSION,
            session_id=OTHER,
            device=DeviceInfo("Safari", "macOS", "27", "192.0.2.1", "Region"),
        )
        self.store.live_sessions.return_value = [other, current]
        self.clock.now.return_value = NOW - TICK
        before = await self.service.devices(current)
        self.assertTrue(before.items[0].is_current)
        self.assertIsNone(before.items[1].ip)
        self.assertIsNone(before.items[1].region)
        for target in (OTHER, None):
            with self.assertRaises(AppError) as error:
                await self.service.revoke(current, target)
            self.assertEqual(error.exception.code, "session_restricted")
        self.store.revoke.assert_not_awaited()
        security.record.assert_not_awaited()

        self.clock.now.return_value = NOW
        after = await self.service.devices(current)
        self.assertIsNone(after.items[0].restricted_until)
        self.assertEqual(after.items[1].ip, "192.0.2.1")
        self.assertEqual(after.items[1].region, "Region")
        await self.service.revoke(current, OTHER)
        self.store.revoke.assert_awaited_once_with(OTHER, NOW)
        security.record.assert_awaited_once_with(
            ACCOUNT, "session_revoked", NOW, OTHER, replace(other.device, ip=None, region=None)
        )

    async def test_renewal_or_revocation_while_waiting_for_lock_invalidates_caller(self) -> None:
        for actor in (replace(SESSION, generation=4), replace(SESSION, revoked_at=NOW)):
            self.store.live_sessions.return_value = [actor, replace(SESSION, session_id=OTHER)]
            with self.assertRaises(AppError) as error:
                await self.service.revoke(SESSION, None)
            self.assertEqual(error.exception.status, 401)
            with self.assertRaises(AppError):
                await self.service.ticket(SESSION)
        self.store.revoke.assert_not_awaited()
        self.store.add_ticket.assert_not_awaited()

    async def test_refresh_retries_return_same_secrets_and_original_expiry(self) -> None:
        self.store.lock_rotation.return_value = SESSION, 2, OP
        self.secrets.unseal.return_value = "access-secret", "refresh-secret"
        self.clock.now.return_value = OP.valid_until - TICK
        pair = await self.service.refresh("token", "web", OP_ID)
        self.secrets.unseal.assert_called_once_with(SESSION_ID, OP_ID, b"encrypted")
        self.assertEqual(pair.session_id, SESSION_ID)
        self.assertEqual(pair.account_id, ACCOUNT)
        self.assertEqual(pair.access_expires_at, SESSION.access_expires_at)
        self.assertEqual((pair.access_token, pair.refresh_token), self.secrets.unseal.return_value)
        self.assertNotIn("secret", repr(pair))
        self.store.touch.assert_not_awaited()
        self.store.rotate.assert_not_awaited()

    async def test_unknown_token_or_invalid_context_does_not_change_session(self) -> None:
        self.store.lock_rotation.return_value = None
        with self.assertRaises(AppError):
            await self.service.refresh("unknown", "web", OTHER)
        self.store.lock_rotation.return_value = SESSION, 3, OP
        with self.assertRaises(AppError):
            await self.service.refresh("token", "web", OTHER, expected_id=OTHER)
        with self.assertRaises(AppError):
            await self.service.refresh("token", "ios", OTHER)
        self.clock.now.return_value = NOW + INACTIVITY
        with self.assertRaises(AppError):
            await self.service.refresh("token", "web", OTHER)
        self.store.rotate.assert_not_awaited()
        self.store.revoke.assert_not_awaited()
        self.store.touch.assert_not_awaited()

    async def test_replay_revokes_and_denies_access(self) -> None:
        security = create_autospec(SecurityRecorder, instance=True)
        self.service.security = security
        self.store.lock_rotation.return_value = SESSION, 2, OP
        with self.assertRaises(AppError) as error:
            await self.service.refresh("token", "web", OTHER, ip="192.0.2.2")
        self.assertEqual(error.exception.status, 401)
        self.store.revoke.assert_awaited_once_with(SESSION_ID, NOW)
        security.record.assert_awaited_once_with(
            ACCOUNT, "refresh_reuse", NOW, SESSION_ID, replace(SESSION.device, ip="192.0.2.2")
        )
        self.store.rotate.assert_not_awaited()

    async def test_socket_grant_expires_on_generation_change_and_revocation(self) -> None:
        self.store.find.return_value = SESSION
        self.assertTrue(await self.service.active(ACCOUNT, SESSION_ID, 3))
        self.assertFalse(await self.service.active(ACCOUNT, SESSION_ID, 2))
        self.assertFalse(await self.service.active(OTHER, SESSION_ID, 3))
        self.store.find.return_value = replace(SESSION, revoked_at=NOW)
        self.assertFalse(await self.service.active(ACCOUNT, SESSION_ID, 3))
