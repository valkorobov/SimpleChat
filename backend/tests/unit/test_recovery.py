from datetime import UTC, datetime, timedelta
from uuid import uuid4

from simplechat.identity.domain.recovery import Recovery


def test_social_threshold_and_lifetimes_have_exact_exclusive_expiry():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    voters = [uuid4() for _ in range(3)]
    request = Recovery(
        uuid4(),
        uuid4(),
        1,
        "full",
        "contacts",
        "test",
        bytes(32),
        now,
        now + timedelta(days=7),
        voters,
    )
    request.vote(voters[0], True, now)
    request.vote(voters[1], True, now + timedelta(minutes=10))
    ready = now + timedelta(hours=24, minutes=10)
    assert not request.approved(ready - timedelta(seconds=1))
    assert request.approved(ready)
    assert not request.active(ready, 2)
    assert not request.active(now + timedelta(days=7), 1)
    request.session_until = ready + timedelta(minutes=15)
    assert request.active(request.session_until - timedelta(microseconds=1), 1)
    assert not request.active(request.session_until, 1)
    request.vote(voters[1], False, ready)
    assert not request.active(ready, 1)
