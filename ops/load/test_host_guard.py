"""Verify that each disposable cluster contributes to connection counts once."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import host_guard


def observer(*rows):
    return SimpleNamespace(
        close=AsyncMock(),
        fetchrow=AsyncMock(return_value={"capacity": 24, "reserved": 3}),
        fetch=AsyncMock(
            return_value=[{"datname": db, "usename": role, "n": n} for db, role, n in rows]
        ),
    )


class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_application_peaks_by_instance_exclude_observers(self):
        stack = SimpleNamespace(
            storage_topology="chat-notifications",
            pg_owners={
                "db": ("identity", "profile", "inbox", "media", "realtime"),
                "db-chat": ("chat",),
                "db-notifications": ("notifications",),
            },
            port=AsyncMock(side_effect=[9101, 9102, 9103]),
            env={"LOAD_DB_PASSWORD": "test"},
        )
        conns = [
            observer(("identity_db", "sc_identity", 3), ("identity_db", "sc_session", 1)),
            observer(
                ("chat_db", "sc_chat", 2),
                ("chat_db", "sc_chat_read", 3),
                ("chat_db", "sc_chat_write", 4),
            ),
            observer(("postgres", "simplechat", 2), ("notifications_db", "sc_notifications", 5)),
        ]
        result = {}
        with patch("host_guard.asyncpg.connect", side_effect=conns) as connect:
            async with host_guard.observe_databases(stack), host_guard.connections(stack, result):
                await asyncio.sleep(0)
        self.assertEqual([x.kwargs["port"] for x in connect.await_args_list], [9101, 9102, 9103])
        self.assertFalse(hasattr(stack, "pg_observers"))
        for conn in conns:
            conn.close.assert_awaited_once()
            conn.fetch.assert_awaited_once()
        peaks = result["postgres_peak"]
        self.assertEqual(peaks["db-notifications"], 5)
        self.assertEqual(peaks["notifications"], 5)
        self.assertEqual(peaks["db-chat"], 9)
        self.assertEqual(peaks["chat_total"], 9)
        self.assertEqual(peaks["identity_total"], 4)
        self.assertEqual(peaks["profile"], 0)
        self.assertEqual(peaks["app_total"], 18)
        self.assertEqual(result["postgres_limits"]["db-notifications"]["client_peak"], 7)

    async def test_empty_samples_bad_routes_and_exhaustion_abort(self):
        for conn in (
            observer(),
            observer(("chat_db", "sc_chat_write", 1)),
            observer(("chat_db", "sc_notifications", 1)),
            observer(("notifications_db", "sc_notifications", 21)),
        ):
            stack = SimpleNamespace(
                pg_owners={"db-notifications": ("notifications",)},
                pg_observers={"db-notifications": (conn, {})},
            )
            limits = {"db-notifications": {"client_peak": 0, "capacity": 24, "reserved": 3}}
            with self.assertRaises(RuntimeError):
                await host_guard.topology_sample(stack, limits)

    async def test_old_probes_do_not_open_connections(self):
        with patch("host_guard.asyncpg.connect") as connect:
            async with host_guard.observe_databases(SimpleNamespace()):
                connect.assert_not_called()
