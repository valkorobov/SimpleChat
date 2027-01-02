"""Private Identity and Chat endpoints used by Go Realtime and Presence."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from uuid import uuid4

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError

from simplechat.bootstrap import directory, realtime, replay, transport
from simplechat.shared.errors import AppError


def rpc_app() -> FastAPI:
    app = FastAPI()

    @app.exception_handler(AppError)
    async def errors(_: Request, error: AppError) -> JSONResponse:
        return JSONResponse({"code": error.code}, status_code=error.status)

    return app


async def test_realtime_consumer_is_owned_by_go(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIMPLECHAT_SERVICE", "realtime")
    with pytest.raises(ValueError, match="Wrong service"):
        await replay.run("replay", "realtime.v1", 0, 0)


async def test_consume_single_use_ticket_and_record_only_counters(monkeypatch):
    app = rpc_app()
    monkeypatch.setenv("SIMPLECHAT_INTERNAL_TOKEN", "a" * 64)
    monkeypatch.setenv("SIMPLECHAT_SESSION_STATS", "1")
    stats = directory.session_stats()
    sessions = AsyncMock()
    current = realtime.Grant(uuid4(), uuid4(), 3)
    sessions.consume.return_value = current

    app.include_router(
        realtime.identity_router(lambda: SimpleNamespace(sessions=sessions), stats),
        dependencies=[Depends(transport.internal_auth)],
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://identity") as client:
        path = "/internal/realtime/consume"
        data = {"ticket": "web-ticket", "client": "web"}
        assert (await client.post(path, json=data)).status_code == 403
        client.headers.update({"X-Internal-Token": "a" * 64})
        assert (await client.post("/internal/realtime/active", json={"ids": []})).status_code == 404
        assert (await client.post(path, json={**data, "client": "other"})).status_code == 422
        sessions.consume.assert_not_awaited()
        for request in (data, {"ticket": "native-ticket", "client": "ios"}):
            result = await client.post(path, json=request)
            assert result.raise_for_status().json() == {
                "account_id": str(current.account_id),
                "session_id": str(current.session_id),
                "generation": current.generation,
            }
        assert sessions.consume.await_args_list == [
            call("web-ticket", "web"),
            call("native-ticket", "ios"),
        ]
        sessions.consume.side_effect = AppError("invalid_ticket", 401)
        assert (await client.post(path, json=data)).status_code == 401
    assert (
        stats["consume"] == 3 and stats["consume_results"] == 2 and stats["consume_failures"] == 1
    )
    assert stats["consume_rpc_us"] >= 0
    assert not any(key.startswith("active") for key in stats)


async def test_chat_readers_and_scoped_peers(monkeypatch):
    monkeypatch.delenv("SIMPLECHAT_CHAT_ACCESS_STATS", raising=False)
    monkeypatch.setenv("SIMPLECHAT_PRESENCE_RPC_KEY", "p" * 64)
    monkeypatch.setenv("SIMPLECHAT_TYPING_RPC_KEY", "t" * 64)
    monkeypatch.setenv("SIMPLECHAT_INTERNAL_TOKEN", "a" * 64)
    chat, actor, peer, membership = uuid4(), uuid4(), uuid4(), uuid4()
    conversations = AsyncMock()
    conversations.readers.return_value = {actor}
    conversations.presence_peers.return_value = {chat: peer}
    conversations.typing_peer.return_value = peer

    def graph():
        return SimpleNamespace(
            conversations=conversations,
            uow=SimpleNamespace(transaction=lambda *, snapshot: nullcontext()),
        )

    app = rpc_app()
    app.include_router(realtime.chat_router(graph), dependencies=[Depends(transport.internal_auth)])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://chat") as client:
        assert (await client.get("/internal/access-stats")).status_code == 404
        for route, key, body, expected in (
            ("readers", "a", {"chat_id": str(chat)}, [str(actor)]),
            ("peers", "p", {"account_id": str(actor)}, {str(chat): str(peer)}),
            (
                "typing-peer",
                "t",
                {"account_id": str(actor), "chat_id": str(chat), "membership_id": str(membership)},
                str(peer),
            ),
        ):
            for token in ("a", "p", "t"):
                result = await client.post(
                    "/internal/realtime/" + route,
                    headers={"X-Internal-Token": token * 64},
                    json=body,
                )
                if token == key:
                    assert result.raise_for_status().json() == expected
                else:
                    assert result.status_code == 403
    conversations.readers.assert_awaited_once_with(chat)
    conversations.presence_peers.assert_awaited_once_with(actor)
    conversations.typing_peer.assert_awaited_once_with(actor, chat, membership)


async def test_chat_access_stats_distinguish_empty_answer_and_unavailable_database(monkeypatch):
    monkeypatch.setenv("SIMPLECHAT_CHAT_ACCESS_STATS", "1")
    monkeypatch.setenv("SIMPLECHAT_INTERNAL_TOKEN", "a" * 64)
    monkeypatch.setenv("SIMPLECHAT_INBOX_RPC_KEY", "b" * 64)
    conversations = AsyncMock()
    conversations.readers.side_effect = [
        set(),
        {uuid4(), uuid4()},
        OperationalError(None, None, Exception()),
    ]
    services = SimpleNamespace(
        conversations=conversations,
        uow=SimpleNamespace(transaction=lambda *, snapshot: nullcontext()),
    )
    app = rpc_app()
    app.include_router(
        realtime.chat_router(lambda: services), dependencies=[Depends(transport.internal_auth)]
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://chat") as client:
        stats = "/internal/access-stats"
        path = "/internal/realtime/readers"
        key = "X-Internal-Token"
        data = {"chat_id": str(uuid4())}
        for headers in ([], [(key, "")], [(key, "a" * 64)] * 2, [(key, "b" * 64)]):
            assert (await client.post(path, headers=headers, json=data)).status_code == 403
        client.headers[key] = "a" * 64
        assert (await client.get(stats)).status_code == 403
        assert (await client.post(path, json={})).status_code == 422
        assert (await client.post(path, json=data)).raise_for_status().json() == []
        assert len((await client.post(path, json=data)).raise_for_status().json()) == 2
        assert (await client.post(path, json=data)).status_code == 503
        client.headers[key] = "b" * 64
        totals = (await client.get(stats)).raise_for_status().json()
        assert totals["readers"] == 3
        assert totals["readers_results"] == 2
        assert totals["readers_failures"] == 1
        assert totals["readers_rpc_us"] >= totals["readers_sql_us"] >= 0
        assert totals["peers"] == totals["typing_peer"] == 0
        assert len(totals) == 18 and all(type(value) is int for value in totals.values())
