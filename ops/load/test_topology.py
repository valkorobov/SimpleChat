"""Private PostgreSQL topology generation, verification and migration barriers."""

import hashlib
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import storage_guard
import topology
from fixture import Stack


def fixture(mode="chat-notifications", *, session="go", diagnostic=False):
    with patch.dict(os.environ, {"LOAD_SESSION": session, "LOAD_CHAT_READ": "both"}, clear=True):
        stack = Stack(None)
    stack.storage_topology = mode
    stack.pg_owners = topology.instances(mode)
    stack.storage_diagnostics = diagnostic
    return stack


def routes(stack):
    services = topology.overlay(stack, True)["services"]
    for service in stack.pg_owners:
        services[service]["environment"] = {"POSTGRES_PASSWORD": stack.env["LOAD_DB_PASSWORD"]}
    admin = f"postgresql+asyncpg://simplechat:{stack.env['LOAD_DB_PASSWORD']}@db/simplechat"
    services["migrate"]["environment"]["SIMPLECHAT_DATABASE_URL"] = admin
    for role, (name, login) in topology.clients(stack.session_mode).items():
        host = topology.destination(stack.storage_topology, name)
        driver = (
            "postgresql"
            if role in {"chat-read", "chat-write", "session", "notifications", "profile", "inbox"}
            else "postgresql+asyncpg"
        )
        key = stack.env[f"SIMPLECHAT_{login.upper()}_PASSWORD"]
        url = f"{driver}://sc_{login}:{key}@{host}/{name}_db"
        services[role] = {"environment": {"SIMPLECHAT_DATABASE_URL": url}}
    return services


class LayoutTests(unittest.TestCase):
    def test_exact_owner_sets_and_equal_aggregate_budgets(self):
        with self.assertRaises(ValueError):
            topology.instances("db-production")
        self.assertEqual(topology.instances(None), {"db": topology.OWNERS})
        for name, expected in (
            ("shared", [7]),
            ("chat", [6, 1]),
            ("chat-notifications", [5, 1, 1]),
        ):
            instances = topology.instances(name)
            self.assertEqual(list(map(len, instances.values())), expected)
            self.assertCountEqual(
                [owner for owners in instances.values() for owner in owners], topology.OWNERS
            )
            totals = [sum(col) for col in zip(*topology.BUDGETS[name].values(), strict=True)]
            self.assertEqual(totals, [131072, 4096, 160])

    def test_overlay_is_ephemeral_and_contains_no_credentials(self):
        for mode in topology.BUDGETS:
            stack = fixture(mode)
            initial = list(stack.command)
            with topology.configured(stack, repeat=False):
                file = Path(stack.command[-1])
                self.assertEqual(stack.command[:-2], initial)
                self.assertEqual(stack.command[stack.command.index("--env-file") + 1], os.devnull)
                raw = file.read_text()
                for k, v in stack.env.items():
                    if k.endswith("_PASSWORD"):
                        self.assertNotIn(v, raw)
                data = json.loads(raw)
                self.assertEqual(
                    data["services"]["inbox"], {"environment": {"SIMPLECHAT_LOAD_LIST_PROBE": "1"}}
                )
                self.assertEqual(
                    data["services"]["migrate"]["environment"]["LOAD_REPEAT_MIGRATIONS"], "0"
                )
                self.assertEqual(len(data["volumes"]), len(stack.pg_owners) - 1)
                for service in stack.pg_owners:
                    self.assertNotIn("track_io_timing=on", data["services"][service]["command"])
            self.assertFalse(file.exists())
            self.assertEqual(stack.command, initial)

    def test_diagnostics_follow_all_instances_and_omit_control_inbox_probe(self):
        stack = fixture(diagnostic=True)
        services = topology.overlay(stack, True)["services"]
        self.assertNotIn("inbox", services)
        self.assertEqual(services["migrate"]["environment"]["LOAD_REPEAT_MIGRATIONS"], "1")
        for role in stack.pg_owners:
            self.assertIn("track_io_timing=on", services[role]["command"])
            self.assertIn("track_wal_io_timing=on", services[role]["command"])
        for role in ("chat", "chat-read", "chat-write"):
            self.assertIn(
                "@db-chat/chat_db", services[role]["environment"]["SIMPLECHAT_DATABASE_URL"]
            )
        url = services["notifications"]["environment"]["SIMPLECHAT_DATABASE_URL"]
        self.assertTrue(url.startswith("postgresql://sc_notifications:"))
        self.assertIn("@db-notifications/notifications_db", url)

    def test_misrouted_login_or_missing_dependency_is_rejected(self):
        for mode in topology.BUDGETS:
            for session in ("go", "split"):
                stack = fixture(mode, session=session)
                topology.verify_routes(stack, routes(stack))
        stack = fixture()
        for name in (
            "chat",
            "chat-write",
            "chat-read",
            "notifications",
            "session",
            "presence",
            "migrate",
        ):
            data = routes(stack)
            data[name]["environment"]["SIMPLECHAT_DATABASE_URL"] = "postgresql://unexpected"
            with self.assertRaises(RuntimeError):
                topology.verify_routes(stack, data)
        data = routes(stack)
        data["migrate"]["depends_on"]["db-chat"]["condition"] = "service_started"
        with self.assertRaises(RuntimeError):
            topology.verify_routes(stack, data)

    def test_profile_and_inbox_require_native_dsn_on_the_same_database(self):
        stack = fixture("shared")
        for role in ("profile", "inbox"):
            data = routes(stack)
            topology.verify_routes(stack, data)
            settings = data[role]["environment"]
            settings["SIMPLECHAT_DATABASE_URL"] = settings["SIMPLECHAT_DATABASE_URL"].replace(
                "postgresql://", "postgresql+asyncpg://"
            )
            with self.assertRaisesRegex(RuntimeError, role):
                topology.verify_routes(stack, data)

    def test_profile_timings_keep_the_default_binary_on_both_routes(self):
        stack = fixture("shared")
        self.assertNotIn("profile", topology.overlay(stack, False)["services"])
        for owner in ("profile", "identity"):
            stack.profile_owner = owner
            services = topology.overlay(stack, False)["services"]
            self.assertEqual(
                services["profile"], {"environment": {"SIMPLECHAT_LOAD_PROFILE_TIMINGS": "1"}}
            )

    def test_live_routes_cover_all_and_only_sql_clients(self):
        stack = fixture()
        lines = "\n".join(
            f"{role} {env['environment']['SIMPLECHAT_DATABASE_URL'].split('@')[1]}"
            for role, env in routes(stack).items()
            if role in topology.clients("go")
        )
        topology.verify_live_routes(stack, lines + "\nweb\nrealtime\napi\n")
        for bad in (
            lines.replace("db-chat/chat_db", "db/chat_db", 1),
            lines + "\nrealtime db/realtime_db",
            lines + "\nchat db-chat/chat_db",
            lines.replace("session db/identity_db", "session"),
        ):
            with self.assertRaises(RuntimeError):
                topology.verify_live_routes(stack, bad)

    def test_dedicated_mounts_must_be_named_and_distinct(self):
        stack = fixture()
        mode = stack.storage_topology
        mounts = storage_guard.expected_mounts(mode)
        spec = {
            "name": stack.name,
            "networks": {},
            "volumes": {v: {"name": stack.name + "_" + v} for _, v in mounts.values()},
            "services": {
                k: {"volumes": [{"type": "volume", "target": target, "source": v}]}
                for k, (target, v) in mounts.items()
            },
        }
        storage_guard.verify_config(stack.name, spec, mode)
        services = spec["services"]
        services["db-chat"]["volumes"][0]["source"] = "pgdata"
        with self.assertRaises(RuntimeError):
            storage_guard.verify_config(stack.name, spec, mode)
        services["db-chat"]["volumes"][0]["source"] = "pgdata-chat"
        services["db-notifications"]["volumes"].append(
            {
                "type": "bind",
                "target": "/var/lib/postgresql/18/docker/pg_wal",
                "source": "/unexpected",
            }
        )
        with self.assertRaises(RuntimeError):
            storage_guard.verify_config(stack.name, spec, mode)


class MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_migration_order_with_local_replay(self):
        calls = []

        async def migrate(owner):
            host = os.environ["SIMPLECHAT_DATABASE_URL"].split("@")[1]
            calls.append((owner, host))

        bootstrap = SimpleNamespace(
            databases=SimpleNamespace(TABLES=topology.OWNERS, migrate=migrate)
        )
        for mode in topology.BUDGETS:
            url = "postgresql+asyncpg://simplechat:" + "a" * 64 + "@db/simplechat"
            with (
                patch.dict(sys.modules, {"simplechat.bootstrap": bootstrap}),
                patch.dict(
                    os.environ,
                    {
                        "LOAD_STORAGE_TOPOLOGY": mode,
                        "SIMPLECHAT_DATABASE_URL": url,
                        "LOAD_REPEAT_MIGRATIONS": "1",
                    },
                ),
            ):
                calls.clear()
                await topology.migrate()
                self.assertEqual(
                    calls,
                    [
                        (owner, topology.destination(mode, owner) + "/simplechat")
                        for owner in topology.OWNERS
                    ]
                    * 2,
                )

    async def test_duplicate_cluster_and_wrong_database_are_rejected(self):
        stack = fixture()
        stack.databases = {}
        for service, owners in stack.pg_owners.items():
            for owner in owners:
                db = stack.databases[owner] = AsyncMock()
                db.fetchrow.return_value = (owner + "_db", service)
                db.fetch.return_value = [
                    (p.name, owner, hashlib.sha256(p.read_bytes()).hexdigest())
                    for p in sorted(
                        (stack.backend / "migrations" / "services" / owner).glob("*.sql")
                    )
                ]

        async def instance(stack, service, owners):
            return service, {}

        with patch.object(topology, "verify_instance", instance):
            result = await topology.verify_instances(stack)
            self.assertEqual(result["db-chat"], {"owners": ["chat"]})
            stack.databases["chat"].fetchrow.return_value = ("chat_db", "db")
            with self.assertRaisesRegex(RuntimeError, "Wrong PostgreSQL"):
                await topology.verify_instances(stack)
        with patch.object(topology, "verify_instance", return_value=("db", {})):
            with self.assertRaisesRegex(RuntimeError, "distinct"):
                await topology.verify_instances(stack)

    async def test_bad_grant_and_missing_connection_reserve(self):
        stack = fixture()
        stack.port = AsyncMock(return_value=12345)
        for override in ("none", "grant", "reserve"):
            conn = AsyncMock()
            grants = [
                {"rolname": "sc_notifications", "datname": "notifications_db", "allowed": True}
            ]
            if override == "grant":
                grants.append(
                    {"rolname": "sc_notifications", "datname": "simplechat", "allowed": True}
                )
            conn.fetch.side_effect = [[("notifications",)], [("notifications_db",)], grants]
            conn.fetchrow.return_value = {
                "shared_buffers_kib": 16384,
                "wal_buffers_kib": 512,
                "max_connections": 24,
                "reserved_connections": 7 if override == "reserve" else 3,
            }
            conn.fetchval.return_value = 123
            with patch("asyncpg.connect", return_value=conn):
                check = topology.verify_instance(stack, "db-notifications", ("notifications",))
                if override == "none":
                    system, info = await check
                    self.assertEqual(system, 123)
                    self.assertEqual(info["app_connections"], 15)
                else:
                    with self.assertRaises(RuntimeError):
                        await check
                conn.close.assert_awaited_once()
