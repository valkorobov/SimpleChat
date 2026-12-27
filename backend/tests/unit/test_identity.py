from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import create_autospec
from uuid import UUID

from simplechat.identity.application.ports.inbound import Profile
from simplechat.identity.application.ports.outbound import (
    AccountStore,
    Credentials,
    InvitationSecrets,
    Passwords,
)
from simplechat.identity.application.use_cases import AccountService
from simplechat.identity.domain import (
    InvalidField,
    Invitation,
    normalize_display_name,
    normalize_login,
    normalize_username,
    validate_invite_limits,
    validate_password,
)
from simplechat.identity.domain.invites import Grant, IssuancePolicy, Reservation
from simplechat.shared.errors import AppError
from simplechat.shared.ports import Clock, Ids, UnitOfWork

NOW = datetime(2026, 12, 13, tzinfo=UTC)
ADMIN_ID = UUID(int=1)
USER_ID = UUID(int=2)
PROFILE = Profile(USER_ID, "maria_k", "Мария")
PASSWORD = "a test password"
INVITE = Invitation(UUID(int=3), ADMIN_ID, NOW - timedelta(days=1), NOW + timedelta(days=1), 2)


class TestAccountRules(TestCase):
    def test_exact_public_name_and_separate_login(self) -> None:
        self.assertEqual(normalize_username("@Maria_K"), "maria_k")
        self.assertEqual(normalize_login("MARIA_K"), "maria_k")
        self.assertEqual(normalize_username("A123"), "a123")
        self.assertEqual(normalize_username("A" * 32), "a" * 32)
        with self.assertRaises(InvalidField):
            normalize_login("@maria_k")
        for value in ("abc", "A" * 33, "Маria", "Kate", "a.bcd", "a-bcd", "@@name", "abcd\n"):
            with self.subTest(value=value), self.assertRaises(InvalidField):
                normalize_username(value)

    def test_display_name_and_password_length(self) -> None:
        self.assertEqual(normalize_display_name("  Мария 🌻 "), "Мария 🌻")
        for value in ("", "    ", "a" * 81, "name\x00", "two\nlines"):
            with self.subTest(value=value), self.assertRaises(InvalidField):
                normalize_display_name(value)
        for size in (12, 128):
            validate_password("ф" * size)
        for size in (11, 129):
            with self.subTest(size=size), self.assertRaises(InvalidField):
                validate_password("ф" * size)

    def test_invite_deadline_and_final_slot(self) -> None:
        self.assertTrue(replace(INVITE, uses=1).can_redeem(NOW))
        self.assertFalse(replace(INVITE, uses=2).can_redeem(NOW))
        self.assertFalse(replace(INVITE, revoked_at=NOW).can_redeem(NOW))
        self.assertFalse(INVITE.can_redeem(INVITE.expires_at))
        for uses, days in ((0, 7), (1, 0), (1, 366), (2**31, 1)):
            with self.subTest(uses=uses, days=days), self.assertRaises(InvalidField):
                validate_invite_limits(uses, days)


class TestAccountScenarios(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.uow = create_autospec(UnitOfWork, instance=True)
        self.uow.transaction.side_effect = lambda **kwargs: nullcontext()
        self.store = create_autospec(AccountStore, instance=True)
        self.store.invite_policy.return_value = IssuancePolicy(True, 1)
        self.passwords = create_autospec(Passwords, instance=True)
        self.passwords.hash.return_value = "hashed-password"
        self.secrets = create_autospec(InvitationSecrets, instance=True)
        self.secrets.generate.return_value = "test-code"
        self.secrets.digest.return_value = b"digest"
        clock = create_autospec(Clock, instance=True)
        clock.now.return_value = NOW
        ids = create_autospec(Ids, instance=True)
        ids.new.return_value = USER_ID
        self.service = AccountService(
            self.uow, self.store, self.passwords, self.secrets, clock, ids
        )

    async def test_only_first_bootstrap_can_create_an_admin(self) -> None:
        self.store.lock_empty_registry.side_effect = [True, False]
        args = ("Private", PASSWORD, "@Maria_K", "Мария")
        self.assertEqual(await self.service.bootstrap_admin(*args), PROFILE)
        with self.assertRaises(AppError) as raised:
            await self.service.bootstrap_admin(*args)
        self.assertEqual(raised.exception.status, 409)
        self.store.add_account.assert_awaited_once_with(
            PROFILE, "private", "hashed-password", NOW, is_admin=True
        )

    async def test_demo_invites_issue_two_fresh_codes_without_resetting_admin(self) -> None:
        self.store.lock_first_admin.side_effect = [None, USER_ID]
        self.store.lock_empty_registry.return_value = True
        self.secrets.generate.side_effect = ["one", "two", "three", "four"]
        first = await self.service.demo_invites(PASSWORD)
        second = await self.service.demo_invites(PASSWORD)
        self.assertEqual([x.code for x in (*first, *second)], ["one", "two", "three", "four"])
        self.assertEqual(self.uow.transaction.call_count, 2)
        self.store.lock_empty_registry.assert_awaited_once()
        self.store.add_account.assert_awaited_once()
        self.assertTrue(self.store.add_account.await_args.kwargs["is_admin"])
        self.assertEqual(self.store.add_invite.await_count, 4)
        for call in self.store.add_invite.await_args_list:
            invite, digest = call.args
            self.assertEqual(invite.issuer_id, USER_ID)
            self.assertEqual(invite.max_uses, 1)
            self.assertEqual(invite.expires_at, NOW + timedelta(days=7))
            self.assertEqual(digest, b"digest")

    async def test_demo_does_not_promote_a_user_if_registry_has_no_admin(self) -> None:
        self.store.lock_first_admin.return_value = None
        self.store.lock_empty_registry.return_value = False
        with self.assertRaisesRegex(AppError, "admin_required"):
            await self.service.demo_invites(PASSWORD)
        self.store.add_account.assert_not_awaited()
        self.store.add_invite.assert_not_awaited()

    async def test_unprivileged_account_denied_and_admin_receives_code_once(self) -> None:
        self.store.invite_grant.return_value = None
        self.store.admin.side_effect = [False, True]
        with self.assertRaises(AppError) as raised:
            await self.service.issue_invite(USER_ID)
        self.assertEqual(raised.exception.status, 403)
        self.secrets.generate.assert_not_called()
        result = await self.service.issue_invite(ADMIN_ID)
        self.assertEqual(result.code, "test-code")
        self.assertNotIn(result.code, repr(result))
        expected = Invitation(USER_ID, ADMIN_ID, NOW, NOW + timedelta(days=7), 1)
        self.store.add_invite.assert_awaited_once_with(expected, b"digest")

    async def test_delegate_can_only_reserve_available_places(self) -> None:
        self.store.admin.return_value = False
        self.store.invite_grant.return_value = Grant(USER_ID, True, 5, 2, 1)
        self.store.reservation.return_value = Reservation(1, 1, NOW + timedelta(days=1))
        with self.assertRaisesRegex(AppError, "invite_quota_exceeded"):
            await self.service.issue_invite(USER_ID, 3)
        self.secrets.generate.assert_not_called()
        self.store.audit_invite.assert_not_awaited()
        result = await self.service.issue_invite(USER_ID, 2)
        self.assertEqual(result.max_uses, 2)
        self.store.invite_policy.assert_awaited_with("read")
        self.store.invite_grant.assert_awaited_with(USER_ID, lock=True)
        self.store.audit_invite.assert_awaited_once_with(
            NOW, USER_ID, USER_ID, result.invite_id, "issued", {"max_uses": 2, "ttl_days": 7}
        )

    async def test_wrong_public_id_cannot_spend_a_valid_code(self) -> None:
        self.store.lock_invite.return_value = INVITE
        with self.assertRaisesRegex(AppError, "invalid_invite"):
            await self.service.register(
                "test-code", "Private", PASSWORD, "Maria_K", "Мария", UUID(int=4)
            )
        self.store.add_account.assert_not_awaited()
        self.store.redeem.assert_not_awaited()
        self.store.invite_policy.assert_not_awaited()

    async def test_register_creates_a_regular_user_before_redeeming(self) -> None:
        self.store.lock_invite.return_value = INVITE
        profile = await self.service.register("test-code", "Private", PASSWORD, "@Maria_K", "Мария")
        self.assertEqual(profile, PROFILE)
        self.assertEqual(set(asdict(profile)), {"account_id", "username", "display_name"})
        self.store.lock_invite.assert_awaited_once_with(b"digest")
        self.store.add_account.assert_awaited_once_with(
            PROFILE, "private", "hashed-password", NOW, is_admin=False
        )
        self.store.redeem.assert_awaited_once_with(INVITE.invite_id, USER_ID, NOW)
        self.uow.transaction.assert_called_once()

    async def test_invalid_invites_have_one_error_and_never_create_accounts(self) -> None:
        for invite in (None, replace(INVITE, uses=2), replace(INVITE, expires_at=NOW)):
            self.store.lock_invite.return_value = invite
            with self.assertRaises(AppError) as raised:
                await self.service.register("test-code", "Private", PASSWORD, "Maria_K", "Мария")
            self.assertEqual(raised.exception.status, 400)
            self.assertEqual(raised.exception.code, "invalid_invite")
        self.store.add_account.assert_not_awaited()
        self.store.redeem.assert_not_awaited()

    async def test_conflict_does_not_consume_invite(self) -> None:
        self.store.lock_invite.return_value = INVITE
        self.store.add_account.side_effect = AppError("username_taken", 409)
        with self.assertRaises(AppError) as raised:
            await self.service.register("test-code", "Private", PASSWORD, "Maria_K", "Мария")
        self.assertEqual(raised.exception.status, 409)
        self.store.redeem.assert_not_awaited()

    async def test_authentication_does_not_disclose_unknown_login(self) -> None:
        credentials = Credentials(PROFILE, "hashed-password")
        self.store.credentials.side_effect = [None, credentials, credentials]
        self.passwords.verify.side_effect = [False, False, True]
        for _ in range(2):
            with self.assertRaises(AppError) as raised:
                await self.service.verify_password("Private", PASSWORD)
            self.assertEqual(raised.exception.status, 401)
            self.assertEqual(raised.exception.code, "invalid_credentials")
        self.passwords.verify.assert_any_await(PASSWORD, None)
        self.assertEqual((await self.service.verify_password("Private", PASSWORD)).profile, PROFILE)
        self.store.credentials.assert_awaited_with("private")

    async def test_batch_lookup_participates_in_caller_transaction(self) -> None:
        self.store.profiles.return_value = {USER_ID: PROFILE}
        self.assertEqual(await self.service.profiles({USER_ID}), {USER_ID: PROFILE})
        self.uow.transaction.assert_not_called()
        self.store.find_profile.return_value = PROFILE
        self.assertEqual(await self.service.find_profile("@MARIA_K"), PROFILE)
        self.store.find_profile.assert_awaited_once_with("maria_k")
        self.store.credentials.assert_not_awaited()
