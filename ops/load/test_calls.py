"""Contract checks for the disposable call workload without starting Docker."""

import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from browser_calls import rpc_counts
from calls import CALLEE, CALLER, PAIR, CallLoad, clock, gateway_errors, negotiate, route_error
from fixture import BACKEND, Stack


class Signaling:
    def __init__(self, peers):
        self.peers = peers
        self.frames = asyncio.Queue()
        self.closed = False
        self.pongs = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def close(self):
        self.closed = True

    async def send(self, raw):
        frame = json.loads(raw)
        if "ticket" in frame:
            self.peers.append(self)
            self.frames.put_nowait({"type": "ready"})
            if len(self.peers) > 1:
                for peer in [self.peers[0], self]:
                    peer.frames.put_nowait({"type": "start", "generation": len(self.peers) - 1})
                    peer.frames.put_nowait({"type": "ping"})
        elif frame["type"] == "pong":
            self.pongs += 1
        else:
            peer = self.peers[-1] if self == self.peers[0] else self.peers[0]
            peer.frames.put_nowait(frame)

    async def recv(self):
        return json.dumps(await self.frames.get())


def scenario(http, *, active=True, sample=None):
    data = (
        [{"user": str(i)} for i in range(300)],
        ["group", "private"],
        [[], list(PAIR)],
        {(1, CALLER): "member"},
    )
    return CallLoad(http, data, None, "test", sample, active)


class CallTests(unittest.IsolatedAsyncioTestCase):
    def test_gateway_error_categories_exclude_raw_paths_and_headers(self):
        error = {
            "logger": "http.log.error",
            "msg": "write tcp: connection reset by peer",
            "request": {"uri": "/private", "headers": {"Cookie": ["secret"]}},
            "status": 502,
        }
        payload = "\n".join(
            ["text", json.dumps(error), json.dumps(error | {"msg": "rejected /private/secret"})]
        )
        self.assertEqual(gateway_errors(payload), {"502 connection reset": 1, "502 other": 1})

    def test_internal_calls_across_response_codes(self):
        readings = """
simplechat_http_duration_seconds_count{http_route="/internal/resolve"} 12
simplechat_http_duration_seconds_count{http_route="/internal/calls/peers",code="200"} 4
simplechat_http_duration_seconds_count{code="403",http_route="/internal/calls/peers"} 2
simplechat_http_duration_seconds_sum{http_route="/internal/calls/peers"} 0.3
simplechat_http_duration_seconds_count{http_route="/v1/calls/current"} 22
"""
        self.assertEqual(
            rpc_counts(readings),
            {"/internal/resolve": 12, "/internal/calls/peers": 6, "/internal/calls/live": 0},
        )
        with self.assertRaises(RuntimeError):
            rpc_counts("")

    def test_isolated_credentials_and_root(self):
        with patch.dict(os.environ, {"SIMPLECHAT_CALLS": "1", "COMPOSE_PROJECT_NAME": "other"}):
            first = Stack(None, backend=BACKEND)
            second = Stack(None)
        self.assertNotEqual(first.name, second.name)
        self.assertNotIn("SIMPLECHAT_CALLS", first.env)
        self.assertEqual(first.source, second.source)
        self.assertIn(str(BACKEND / "compose.yaml"), first.command)
        for key in ("CALLS_CHAT", "CALLS_IDENTITY", "VOIP", "WEB_CALL"):
            name = "SIMPLECHAT_" + key + "_RPC_KEY"
            self.assertNotEqual(first.env[name], second.env[name])

    def test_error_labels_exclude_ids_and_query(self):
        request = httpx.Request("POST", f"https://test/v1/calls/{uuid4()}/ticket?secret=x")
        self.assertEqual(
            route_error(httpx.Response(503, request=request)), "POST /v1/calls/{id}/ticket 503"
        )

    async def test_complete_reconnect_and_fresh_tickets(self):
        peers = []
        cid = str(uuid4())
        events = []
        tickets = []

        def answer(request):
            user = int(request.headers["user"])
            path = request.url.path.removeprefix("/v1/calls")
            body = json.loads(request.content) if request.content else {}
            self.assertIn(user, PAIR)
            if path.endswith("/ticket"):
                self.assertEqual(body, {"endpoint_id": load.endpoints[user]})
                tickets.append(user)
                return httpx.Response(200, json={"ticket": str(uuid4())})
            if path == "/current":
                self.assertEqual(user, CALLEE)
            else:
                events.append((user, path))
                self.assertEqual(body["endpoint_id"], load.endpoints[user])
                self.assertIn("request_id", body)
                for target in PAIR:
                    load.notify(target, {"v": 1, "type": "call.changed"})
            if path.endswith("/end"):
                for peer in peers:
                    if not peer.closed:
                        peer.frames.put_nowait({"type": "ended"})
                return httpx.Response(200, json={"call": None})
            return httpx.Response(200, json={"call": {"call_id": cid, "selected": True}})

        async with httpx.AsyncClient(
            base_url="https://test", transport=httpx.MockTransport(answer)
        ) as http:
            load = scenario(http)
            load.ready.set()
            with patch("calls.websockets.connect", side_effect=lambda *a, **k: Signaling(peers)):
                await load.call(clock() - 20, 10)
        self.assertEqual(load.completed, 1)
        self.assertEqual(
            events, [(CALLER, ""), (CALLEE, f"/{cid}/accept"), (CALLER, f"/{cid}/end")]
        )
        self.assertEqual(tickets, [CALLER, CALLEE, CALLEE])
        self.assertEqual([peer.pongs for peer in peers], [2, 1, 1])
        self.assertTrue(all(peer.closed for peer in peers))
        self.assertEqual(load.profile()["milliseconds"]["call.create_hint"]["n"], 1)
        self.assertEqual(load.profile()["milliseconds"]["call.reconnect"]["n"], 1)
        self.assertFalse(load.errors)

    async def test_reconnect_must_start_new_generation(self):
        first, second = Signaling([]), Signaling([])
        for peer in (first, second):
            peer.frames.put_nowait({"type": "start", "generation": 1})
        with self.assertRaisesRegex(RuntimeError, "generation"):
            await negotiate(first, second, previous=1)

    async def test_control_negotiates_but_must_receive_no_calls(self):
        load = scenario(None, active=False)
        self.assertIsNotNone(load.on_call)
        load.notify(CALLER, {"v": 1, "type": "call.changed"})
        self.assertEqual(load.errors["unexpected_call_hint"], 1)

    async def test_measurement_survives_call_failure(self):
        memory = {"realtime": {"pss_end_mib": None}}
        sample = AsyncMock(
            side_effect=[
                ({"realtime": 1, "file-delivery": 7}, {}),
                ({"realtime": 10, "file-delivery": 7}, memory),
            ]
        )
        load = scenario(None, sample=sample)
        load.ready.set()
        with patch.object(load, "command", side_effect=TimeoutError):
            async with load.measured(10):
                pass
        self.assertEqual(load.errors["call.create.TimeoutError"], 1)
        self.assertEqual(load.measurement["memory"], memory)
        self.assertGreater(load.measurement["cpu_percent"]["realtime"], 0)


if __name__ == "__main__":
    unittest.main()
