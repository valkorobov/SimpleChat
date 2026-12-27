import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from simplechat.sync.infrastructure.signaling import Incoming, MediaSession, MediaStateV2

examples = json.loads(
    (Path(__file__).resolve().parents[3] / "contracts" / "call-media-v2.json").read_text()
)


@pytest.mark.parametrize(
    "fields",
    [
        {"camera": "unknown"},
        {"camera": "requested"},
        {"camera": "on", "request_id": "invalid"},
        {"request_id": str(uuid4())},
        {"receive": True},
        {"receive": 1, "reply_to": str(uuid4())},
        {"reply_to": "invalid"},
        {"generation": 0},
        {"side": "caller"},
    ],
)
def test_invalid_media_fields(fields: dict[str, object]) -> None:
    frame = {"type": "media", "generation": 1, "camera": "off", "receive": False}
    with pytest.raises(ValidationError):
        Incoming.model_validate_json(json.dumps(frame | fields))


@pytest.mark.parametrize("elapsed", [-1, 86_400_001, 1.5, True, "100"])
def test_first_frame_time_is_bounded(elapsed: object) -> None:
    frame = {"type": "video_frame", "generation": 1, "elapsed_ms": elapsed}
    with pytest.raises(ValidationError):
        Incoming.model_validate_json(json.dumps(frame))


@pytest.mark.parametrize("frame", examples["valid"])
def test_media_v2_wire_format(frame):
    snapshot = Incoming.model_validate_json(json.dumps(frame)).root
    assert isinstance(snapshot, MediaStateV2)
    assert snapshot.model_dump() == frame


@pytest.mark.parametrize("frame", examples["invalid"])
def test_invalid_media_v2_wire_format(frame):
    with pytest.raises(ValidationError):
        Incoming.model_validate_json(json.dumps(frame))


def test_consent_is_bound_to_sender_request_source_and_deadline():
    off = MediaStateV2(
        type="media_v2",
        generation=1,
        source="none",
        state="off",
        request_id=None,
        reply_to=None,
        receive=False,
        receive_limit="360p",
    )
    screen = off.model_copy(
        update={"source": "screen", "state": "requested", "request_id": str(uuid4())}
    )
    approve = off.model_copy(update={"reply_to": screen.request_id.upper(), "receive": True})
    active = screen.model_copy(update={"state": "on"})
    session = MediaSession()
    assert not session.sending(active, 0)
    assert session.sending(screen, 1)
    assert not session.sending(active, 2)
    assert session.sending(screen, 20)  # Retransmission does not reset timeout.
    assert session.incoming(approve, 21) == off
    assert not session.sending(active, 22)
    assert session.sending(off, 23)
    assert not session.sending(screen, 24)

    session = MediaSession()  # A new generation starts with no authorizations.
    assert session.incoming(approve, 0) == off
    assert session.sending(screen, 1)
    assert session.incoming(approve, 2) == approve
    assert session.sending(active, 50)  # Waiting for the picker after approval is fine.
    assert not session.sending(active.model_copy(update={"source": "camera"}), 51)
    revoke = approve.model_copy(update={"receive": False})
    assert session.incoming(revoke, 52) == revoke
    assert session.incoming(approve, 53) == off
    assert not session.sending(active, 54)
    assert session.sending(off, 55)
