"""Client-side WSS state, visibility checks and private benchmark protocol."""

import asyncio
import json
import unittest
from collections import defaultdict
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import remote_load
from presence_traffic import PresenceTraffic, snapshot

NOW = "2026-01-01T10:00:00Z"
CHATS = [f"private-chat-{i}" for i in range(250)]


def item(index, online):
    return {"chat_id": CHATS[index], "online": online, "last_seen_at": None if online else NOW}


class Socket:
    def __init__(self, peers, enabled):
        self.peers = peers
        self.enabled = enabled
        self.frames = asyncio.Queue()
        self.pongs = 0

    def change(self):
        if self.user < 200:
            return
        for peer in self.peers.get(self.user ^ 1, ()):
            if peer.enabled:
                peer.frames.put_nowait('{"v":1,"type":"presence.changed"}')

    async def send(self, frame):
        body = json.loads(frame)
        if body == {"v": 1, "type": "pong"}:
            self.pongs += 1
        else:
            self.user = int(body["ticket"])
            if self.enabled and not self.peers[self.user]:
                self.change()
            self.peers[self.user].add(self)

    async def recv(self):
        return json.dumps({"v": 1, "type": "ready", "presence": self.enabled})

    async def close(self):
        self.peers[self.user].remove(self)
        if self.enabled and not self.peers[self.user]:
            self.change()
        self.frames.put_nowait(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        frame = await self.frames.get()
        if frame is None:
            raise StopAsyncIteration
        return frame


class TrafficTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.peers = defaultdict(set)
        self.load = PresenceTraffic(None, ([], CHATS, [], {}), None, "localhost:1234")

        async def open_socket(url, **kwargs):
            return Socket(self.peers, "?presence=1" in url)

        async def api(user, path, **kwargs):
            if path == "/sessions/ws-tickets":
                return {"ticket": str(user)}
            self.assertEqual(path, "/presence")
            items = []
            if user ^ 1 in self.peers:
                items.append(item(1, bool(self.peers[user ^ 1])))
            return {"server_time": NOW, "items": items}

        self.load.api = AsyncMock(side_effect=api)
        self.enterContext(patch("presence_traffic.websockets.connect", open_socket))
        self.addAsyncCleanup(self.load.close)

    def test_exact_snapshot_distinguishes_hidden_offline_and_unknown(self):
        page = {"server_time": NOW, "items": []}
        self.assertEqual(snapshot(page, 0, CHATS, False), "empty")
        page["items"].append(item(1, True))
        with self.assertRaises(ValueError):
            snapshot(page, 0, CHATS, False)
        self.assertEqual(snapshot(page, 200, CHATS, False), "online")
        with self.assertRaises(ValueError):
            snapshot(page, 200, CHATS, True)
        page["items"].extend(item(i, False) for i in range(51, 250))
        self.assertEqual(snapshot(page, 200, CHATS, True), "online")
        page["items"][50]["last_seen_at"] = None
        with self.assertRaises(TypeError):
            snapshot(page, 200, CHATS, True)

    async def test_real_background_tasks_survive_end_of_window_and_reconcile_two_tabs(self):
        result = await self.load.command({"phase": "connect", "count": 2, "seconds": 0.02})
        self.assertFalse(result["errors"])
        self.assertEqual(result["states"], {"online": 2})
        self.assertEqual(result["read_reasons"]["ready"], 2)
        self.assertNotIn("private-chat", json.dumps(result))
        first = self.load.primary[200].ws
        first.frames.put_nowait('{"v":1,"type":"ping"}')
        result = await self.load.command({"phase": "stable", "seconds": 0.01})
        self.assertEqual(result["pongs"], 1)
        self.assertEqual(first.pongs, 1)
        self.assertEqual(result["wss"], 2)
        self.assertFalse(result["errors"])
        await self.load.transition(200)
        self.assertEqual(len(self.load.tabs), 2)
        self.assertIsNot(self.load.primary[200].ws, first)
        self.assertEqual(self.load.signals[201], 2)
        self.assertEqual(len(self.load.metrics["offline"]), 1)
        self.assertEqual(len(self.load.metrics["online"]), 1)
        self.assertFalse(self.load.errors)
        self.assertEqual((await self.load.command({"phase": "close"}))["wss"], 0)

    async def test_legacy_control_skips_snapshots_and_flags_unexpected_close(self):
        result = await self.load.command(
            {"phase": "connect", "count": 2, "seconds": 0.02, "presence": False}
        )
        self.assertFalse(result["errors"])
        self.assertFalse(result["read_reasons"])
        await self.load.primary[200].ws.close()
        result = await self.load.command({"phase": "stable", "seconds": 0.01})
        self.assertEqual(result["wss"], 1)
        self.assertEqual(result["errors"]["disconnected"], 1)
        self.assertEqual(result["errors"]["missing_socket"], 1)

    async def test_missing_heartbeat_and_invalid_status_are_counted(self):
        await self.load.command({"phase": "connect", "count": 2, "seconds": 0.02})
        self.load.window = "stable"
        self.load.api = AsyncMock(return_value={"server_time": NOW, "items": []})
        await self.load.read(200, "signal")
        with patch("presence_traffic.asyncio.sleep", AsyncMock()):
            result = await self.load.command({"phase": "stable", "seconds": 30})
        self.assertEqual(result["errors"], {"missing_heartbeat": 2, "false_offline": 1})

    async def test_coordinator_reuses_population_and_closes_it_when_pipe_breaks(self):
        @asynccontextmanager
        async def tunnel(*args):
            yield (None, None, None, None), {}

        def command(phase):
            return (remote_load.PREFIX + json.dumps(["presence", {"phase": phase}])).encode()

        process = SimpleNamespace(
            stdin=SimpleNamespace(write=lambda line: None, drain=AsyncMock()),
            stdout=SimpleNamespace(
                readline=AsyncMock(side_effect=[command("connect"), command("stable"), b""])
            ),
        )
        generator = SimpleNamespace(command=AsyncMock(return_value={}), close=AsyncMock())
        with (
            patch("remote_load.tunnel", tunnel),
            patch("remote_load.latency", AsyncMock(return_value={})),
            patch("presence_traffic.PresenceTraffic", return_value=generator) as ctor,
            self.assertRaisesRegex(RuntimeError, "Coordinator disconnected"),
        ):
            await remote_load.serve(None, process, None)
        ctor.assert_called_once()
        self.assertEqual(generator.command.await_count, 2)
        generator.close.assert_awaited_once()
