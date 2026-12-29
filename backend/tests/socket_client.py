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
        async with asyncio.timeout(10):
            await inbound.put({"type": "websocket.connect"})
            if ticket is not None or raw is not None:
                assert (await outbound.get())["type"] == "websocket.accept"
                frame = json.dumps({"ticket": ticket}) if raw is None else raw
                await inbound.put({"type": "websocket.receive", "text": frame})
            yield outbound
    finally:
        await inbound.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(task, timeout=5)
