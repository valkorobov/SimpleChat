from time import time
from uuid import uuid4

import pytest

from simplechat.calls.infrastructure.config import CallConfig


@pytest.fixture(autouse=True)
def clear_call_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for suffix in (
        "CALLS",
        "CALLS_ACCOUNTS",
        "VIDEO_CALLS",
        "VIDEO_CALLS_ACCOUNTS",
        "CALL_MEDIA_V2",
        "TURN_URLS",
        "TURN_SECRET",
        "TURN_RELAY_ONLY",
    ):
        monkeypatch.delenv(f"SIMPLECHAT_{suffix}", raising=False)


def test_video_pilot_only_narrows_existing_access(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b, c = uuid4(), uuid4(), uuid4()
    monkeypatch.setenv("SIMPLECHAT_CALLS", "1")
    monkeypatch.setenv("SIMPLECHAT_CALLS_ACCOUNTS", f"{a}, {b}")
    assert not CallConfig.load().supports_video(a)
    monkeypatch.setenv("SIMPLECHAT_VIDEO_CALLS", "1")
    assert CallConfig.load().supports_video(a)
    assert not CallConfig.load().media_v2
    monkeypatch.setenv("SIMPLECHAT_CALL_MEDIA_V2", "true")
    assert not CallConfig.load().media_v2
    monkeypatch.setenv("SIMPLECHAT_CALL_MEDIA_V2", "1")
    assert CallConfig.load().media_v2
    monkeypatch.setenv("SIMPLECHAT_VIDEO_CALLS_ACCOUNTS", f"{a}, {c}")
    cfg = CallConfig.load()
    assert cfg.supports_video(a) and not cfg.supports_video(c)
    assert cfg.supports(b) and not cfg.supports_video(b)
    assert not cfg.video_pair(a, b) and not cfg.video_pair(b, a)
    monkeypatch.setenv("SIMPLECHAT_VIDEO_CALLS_ACCOUNTS", "bad-uuid")
    cfg = CallConfig.load()
    assert cfg.supports(a) and not cfg.supports_video(a)
    assert not cfg.media_v2


def test_pilot_and_short_lived_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = uuid4(), uuid4()
    assert not CallConfig.load().supports(a)
    monkeypatch.setenv("SIMPLECHAT_CALLS", "1")
    monkeypatch.setenv("SIMPLECHAT_CALLS_ACCOUNTS", f"{a}, {b}")
    monkeypatch.setenv("SIMPLECHAT_TURN_SECRET", "a" * 64)
    monkeypatch.setenv(
        "SIMPLECHAT_TURN_URLS", "stun:example.org,turns:example.org:5349?transport=tcp"
    )
    config = CallConfig.load()
    assert config.supports(a) and config.supports(b) and not config.supports(uuid4())
    stun, turn = config.ice_servers()
    assert not config.relay_only and not stun.credential and turn.credential
    assert turn.username and abs(int(turn.username.split(":")[0]) - time() - 3600) < 3
    assert config.secret not in repr(config) and config.secret not in turn.model_dump_json()
    monkeypatch.setenv("SIMPLECHAT_TURN_RELAY_ONLY", "1")
    restricted = CallConfig.load()
    (relay,) = restricted.ice_servers()
    assert restricted.relay_only and relay.urls == turn.urls
    assert relay.username != turn.username and relay.credential != turn.credential


@pytest.mark.parametrize(
    "key,value",
    [
        ("CALLS_ACCOUNTS", "invalid-uuid"),
        ("TURN_URLS", "turn:example.org"),
        ("TURN_URLS", "stun:example.org:70000"),
        ("TURN_RELAY_ONLY", "1"),
        ("TURN_RELAY_ONLY", "true"),
    ],
)
def test_invalid_config_disables_only_calls(
    monkeypatch: pytest.MonkeyPatch, key: str, value: str
) -> None:
    monkeypatch.setenv("SIMPLECHAT_CALLS", "1")
    monkeypatch.setenv("SIMPLECHAT_" + key, value)
    assert CallConfig.load() == CallConfig()


def test_shared_pilot_needs_no_turn_config(monkeypatch: pytest.MonkeyPatch) -> None:
    from simplechat.calls.infrastructure.config import CallPilot

    account = uuid4()
    monkeypatch.setenv("SIMPLECHAT_CALLS", "1")
    monkeypatch.setenv("SIMPLECHAT_CALLS_ACCOUNTS", str(account))
    monkeypatch.setenv("SIMPLECHAT_WEB_CALL_PUSH", "1")
    monkeypatch.setenv("SIMPLECHAT_TURN_RELAY_ONLY", "1")
    pilot = CallPilot.load()
    assert pilot.supports(account) and not pilot.supports(uuid4())
    assert pilot.web_call_push
    assert not CallConfig.load().enabled
