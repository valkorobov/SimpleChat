"""Exchange ASGI frames on the FastAPI event loop and await the disconnect."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI


@asynccontextmanager
async def web_socket(
    app: FastAPI,
    ticket: str | None,
    *,
    path: str = "/v1/events",
    headers: dict[str, str] | None = None,
    raw: str | None = None,
    typing: bool = False,
    presence: bool = False,
    calls: bool = False,
    rooms: bool = False,
    video: bool = False,
    media_v2: bool = False,
    frames: asyncio.Queue[dict[str, Any]] | None = None,
) -> AsyncIterator[asyncio.Queue[dict[str, Any]]]:
    inbound: asyncio.Queue[dict[str, Any]] = frames if frames is not None else asyncio.Queue()
    outbound: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    if headers is None:
        headers = {"x-simplechat-client": "ios"}
    scope = {
        "type": "websocket",
        "scheme": "wss",
        "path": path,
        "query_string": b"&".join(
            filter(
                None,
                (
                    b"typing=1" if typing else b"",
                    b"presence=1" if presence else b"",
                    b"calls=1" if calls else b"",
                    b"rooms=1" if rooms else b"",
                    b"video=1" if video else b"",
                    b"media=2" if media_v2 else b"",
                ),
            )
        ),
        "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        "subprotocols": [],
    }
    task = asyncio.create_task(app(scope, inbound.get, outbound.put))
    try:
        async with asyncio.timeout(35 if presence else 10):
            await inbound.put({"type": "websocket.connect"})
            if ticket is not None or raw is not None:
                assert (await outbound.get())["type"] == "websocket.accept"
                frame = json.dumps({"ticket": ticket}) if raw is None else raw
                await inbound.put({"type": "websocket.receive", "text": frame})
            yield outbound
    finally:
        await inbound.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(task, timeout=5)


def realtime_proxy(http, origin, token):
    """Run the same frame assertions against Go's real WebSocket handshake and stream."""
    import httpx
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed

    closed = 0

    async def proxy(scope, receive, send):
        nonlocal closed
        if scope["type"] == "http":
            return await http(scope, receive, send)
        assert (await receive())["type"] == "websocket.connect"
        url = origin.replace("http://", "ws://") + scope["path"]
        if query := scope["query_string"]:
            url += "?" + query.decode()
        headers = [(key.decode(), value.decode()) for key, value in scope["headers"]]
        ready = False
        async with connect(url, additional_headers=headers, proxy=None) as ws:
            await send({"type": "websocket.accept"})

            async def write():
                while True:
                    message = await receive()
                    if message["type"] == "websocket.disconnect":
                        if message["code"] == 1006:
                            ws.transport.abort()
                        else:
                            await ws.close(message["code"])
                        return
                    await ws.send(message["text"])

            async def read():
                nonlocal ready
                try:
                    while True:
                        frame = await ws.recv()
                        if not ready:
                            ready = json.loads(frame)["type"] == "ready"
                        await send({"type": "websocket.send", "text": frame})
                except ConnectionClosed:
                    await send({"type": "websocket.close", "code": ws.close_code})

            tasks = [asyncio.create_task(read()), asyncio.create_task(write())]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        if ready:
            # Go finishes Presence cleanup after replying to the WebSocket close.
            # Await that boundary before the next test assertion about online state.
            closed += 1
            async with httpx.AsyncClient(
                base_url=origin, trust_env=False, headers={"X-Internal-Token": token}
            ) as client:
                while True:
                    result = await client.get("/internal/stats")
                    if result.raise_for_status().json()["closed"] >= closed:
                        break
                    await asyncio.sleep(0.01)

    return proxy
