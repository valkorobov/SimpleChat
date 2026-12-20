from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import create_autospec
from uuid import uuid4

import pytest

from simplechat.identity.application.ports.outbound.security import PersonalChanges, SecurityStore
from simplechat.identity.application.use_cases.security import SecurityService
from simplechat.identity.domain.security import RETENTION, SecurityEvent, is_important
from simplechat.identity.domain.sessions import ACCESS_TTL, DeviceInfo, Session
from simplechat.shared.errors import AppError
from simplechat.shared.ports import Clock, UnitOfWork

NOW = datetime(2026, 12, 20, tzinfo=UTC)
SESSION = Session(uuid4(), uuid4(), "ios", 1, NOW, NOW + ACCESS_TTL, None, NOW)
DEVICE = DeviceInfo("Другой браузер", "macOS", "27", "192.0.2.1", "Регион")
ALERT = SecurityEvent(7, "login", NOW, uuid4(), DEVICE, 1, True)


@pytest.fixture
def security() -> SecurityService:
    uow = create_autospec(UnitOfWork, instance=True)
    uow.transaction.side_effect = lambda **kwargs: nullcontext()
    store = create_autospec(SecurityStore, instance=True)
    clock = create_autospec(Clock, instance=True)
    clock.now.return_value = NOW
    return SecurityService(uow, store, create_autospec(PersonalChanges, instance=True), clock)


@pytest.mark.parametrize(
    ("kind", "count", "visible"),
    [
        ("registration", 1, False),
        ("login", 1, True),
        ("logout", 1, False),
        ("session_revoked", 1, True),
        ("refresh_reuse", 1, True),
        ("login_failed", 2, False),
        ("login_failed", 4, False),
        ("login_failed", 5, True),
    ],
)
def test_system_alert_visibility(kind: str, count: int, visible: bool) -> None:
    assert is_important(kind, count) is visible


async def test_only_details_expose_network_and_respect_restriction_boundary(
    security: SecurityService,
) -> None:
    security.store.get.return_value = ALERT
    security.store.page.return_value = [ALERT]
    security.store.read_position.return_value = (0, 1)
    hidden = replace(DEVICE, ip=None, region=None)
    page = await security.events(SESSION, True, None, 1)
    assert page.items[0].device == hidden
    restricted = replace(SESSION, restricted_until=NOW + timedelta(microseconds=1))
    assert (await security.detail(restricted, ALERT.id)).device == hidden
    released = replace(SESSION, restricted_until=NOW)
    assert (await security.detail(released, ALERT.id)).device == DEVICE
    security.store.get.assert_awaited_with(SESSION.account_id, NOW - RETENTION, ALERT.id)


async def test_read_only_signals_new_positions(security: SecurityService) -> None:
    security.store.get.return_value = ALERT
    security.store.advance.side_effect = [True, False]
    await security.mark_read(SESSION, ALERT.id)
    await security.mark_read(SESSION, ALERT.id)
    security.changes.user_changed.assert_awaited_once_with(SESSION.account_id)
    security.store.get.return_value = None
    with pytest.raises(AppError, match="security_event_not_found"):
        await security.mark_read(SESSION, ALERT.id)
    security.changes.user_changed.assert_awaited_once()
