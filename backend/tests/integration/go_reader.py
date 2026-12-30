"""Loopback HTTP bridge for SIMPLECHAT_TEST_CHAT_READ_GO, a local reader binary."""

import asyncio
import os
import socket
from contextlib import asynccontextmanager

import httpx
import uvicorn
from starlette.requests import Request
from starlette.responses import Response


@asynccontextmanager
async def _identity_url(identity):
    # Expose just this RPC to the binary. Identity verifies the real per-service
    # key, session, activity and revocations in the same fixture as the writer.
    async def resolve(scope, receive, send):
        if scope["path"] == "/internal/resolve":
            await identity(scope, receive, send)
        else:
            await Response(status_code=404)(scope, receive, send)

    server = uvicorn.Server(
        uvicorn.Config(
            resolve,
            lifespan="off",
            access_log=False,
            log_config=None,
            proxy_headers=False,
            ws="none",
        )
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("Identity test bridge stopped during startup")
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            await task


@asynccontextmanager
async def go_reader(database_url, web_origin, identity):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        listen = f"127.0.0.1:{sock.getsockname()[1]}"

    async with (
        _identity_url(identity) as identity_url,
        httpx.AsyncClient(base_url=f"http://{listen}", trust_env=False) as client,
    ):
        process = await asyncio.create_subprocess_exec(
            os.environ["SIMPLECHAT_TEST_CHAT_READ_GO"],
            env={
                "SIMPLECHAT_SERVICE": "chat-read",
                "SIMPLECHAT_DATABASE_URL": database_url,
                "SIMPLECHAT_CHAT_READ_LISTEN": listen,
                "SIMPLECHAT_IDENTITY_URL": identity_url,
                "SIMPLECHAT_WEB_ORIGIN": web_origin,
                "SIMPLECHAT_CHAT_READ_IDENTITY_RPC_KEY": os.environ[
                    "SIMPLECHAT_CHAT_READ_IDENTITY_RPC_KEY"
                ],
                "SIMPLECHAT_INBOX_RPC_KEY": os.environ["SIMPLECHAT_INBOX_RPC_KEY"],
            },
        )
        try:
            async with asyncio.timeout(10):
                while True:
                    if process.returncode is not None:
                        raise RuntimeError(
                            f"Chat Read exited during startup ({process.returncode})"
                        )
                    try:
                        health = await client.get("/health")
                    except httpx.ConnectError:
                        await asyncio.sleep(0.025)
                        continue
                    assert health.raise_for_status().json() == {"service": "chat-read"}
                    break

            async def proxy(scope, receive, send):
                request = Request(scope, receive)
                path = scope["raw_path"]
                if query := scope["query_string"]:
                    path += b"?" + query
                result = await client.request(
                    request.method,
                    client.base_url.copy_with(raw_path=path),
                    headers=scope["headers"],
                    content=await request.body(),
                )
                response = Response(result.content, status_code=result.status_code)
                response.raw_headers.extend(
                    (key, value)
                    for key, value in result.headers.raw
                    if key.lower()
                    not in {b"content-length", b"content-encoding", b"transfer-encoding"}
                )
                await response(scope, receive, send)

            yield proxy
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 5)
                except TimeoutError:
                    process.kill()
                    await process.wait()
