import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from simplechat.sync.infrastructure.signaling import Incoming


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
