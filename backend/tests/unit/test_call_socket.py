"""Signal channel failures as observed by existing Web and iOS clients."""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, WebSocket
from redis.exceptions import RedisError

from simplechat.calls.api import signaling
from simplechat.shared.errors import AppError
from tests.socket_client import web_socket

PATH = "/v1/calls/signal"


@pytest.mark.parametrize(
    ("failure", "closed", "sent"),
    [
        ("access_at_join", 1008, []),
        ("redis_at_join", 1013, []),
        ("authorization_revoked", 1000, ["ready", "ended"]),
        ("access_at_pulse", 1013, ["ready"]),
        ("sequence_gap", 1013, ["ready"]),
    ],
)
async def test_signal_close_on_failed_check_or_missing_frame(monkeypatch, failure, closed, sent):
    store = MagicMock()
    store.consume = AsyncMock(return_value=(object(), "caller"))
    store.signal = AsyncMock(return_value=1)
    check = AsyncMock()
    unavailable = AppError("identity_unavailable", 503)
    if failure == "access_at_join":
        check.side_effect = unavailable
    elif failure == "redis_at_join":
        store.consume.side_effect = RedisError()
    elif failure in {"authorization_revoked", "access_at_pulse"}:
        monkeypatch.setattr(signaling, "PING_INTERVAL", 0)
        revoked = AppError("call_unavailable", 403)
        check.side_effect = [None, revoked if failure == "authorization_revoked" else unavailable]

    @asynccontextmanager
    async def listen(room):
        async def messages():
            if failure == "sequence_gap":
                yield '{"to":"caller","seq":2}'
            await asyncio.Event().wait()

        yield messages()

    store.listen = listen
    app = FastAPI()

    @app.websocket(PATH)
    async def signal(socket: WebSocket):
        channel = signaling.SignalConnection(socket, store, check, lambda room: False)
        await channel.serve("https://chat.test")

    async with web_socket(app, "a" * 32, path=PATH) as frames:
        for kind in sent:
            assert json.loads((await frames.get())["text"]) == {"type": kind}
        assert (await frames.get())["code"] == closed
    assert [row.args[3] for row in store.signal.await_args_list] == (
        ["join", "leave"] if sent else []
    )
