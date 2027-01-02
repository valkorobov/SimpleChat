"""Media pilot contract and guard tests. No Docker or external connections."""

import json
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import media_pilot as pilot
import media_workload as workload
from media_failures import outage


class Inputs(unittest.TestCase):
    def test_batch_and_separate_bursts(self):
        with (
            patch.object(workload, "binary", side_effect=lambda i, size: ("file", i, size)),
            patch.object(workload, "photo", side_effect=lambda i: ("photo", i, 12)),
            patch.object(workload, "av", side_effect=lambda i, kind: (kind, i, 0)),
        ):
            groups = workload.corpus(False, set(pilot.SCENARIOS))
        batch = groups["batch"]
        self.assertEqual(len(set(batch)), 100)
        self.assertEqual(
            Counter((kind, size) for kind, _, size in batch),
            {
                ("file", 1): 20,
                ("file", 10): 20,
                ("photo", 12): 30,
                ("video", 0): 10,
                ("voice", 0): 20,
            },
        )
        self.assertEqual([x[-1] for x in groups["large"]], [100] * 3)
        self.assertEqual([x[-1] for x in groups["burst"]], [10] * 4)
        self.assertEqual(workload.corpus(False, {"idle", "text"}), {})

    def test_percentiles_need_enough_observations(self):
        small = workload.timings([0.1, 0.2])
        self.assertEqual(small["samples"], [100, 200])
        self.assertNotIn("p95", small)
        self.assertEqual(workload.timings(range(1, 21))["p95"], 19000)

    def test_only_project_local_tags(self):
        stack = SimpleNamespace(name="sc-load-local")
        role = {"build": {"context": "."}, "image": stack.name + "-backend:local"}
        self.assertEqual(
            pilot.build_tags(stack, {"migrate": role, "db": {"image": "postgres:18-alpine"}}),
            {"backend:local": role["image"]},
        )
        with self.assertRaises(RuntimeError):
            pilot.build_tags(
                stack, {"migrate": role, "bad": role | {"image": stack.name + "-bad:latest"}}
            )

    def test_signature_source_must_be_named(self):
        for value in ("", "user/path", "/tmp", "snapshot:rw", "../signatures"):
            with self.assertRaises(ValueError):
                pilot.MediaProject(value, None, False).configure(None)
        with self.assertRaises(ValueError):
            pilot.MediaProject("signatures", None, True).configure(None)


class Isolation(unittest.IsolatedAsyncioTestCase):
    async def test_only_go_worker_is_accepted_for_pilot_cache(self):
        stack = SimpleNamespace(name="sc-load-local", compose=AsyncMock())
        stack.compose.return_value = json.dumps(
            {
                "services": {
                    "media": {"build": {"context": "."}, "image": stack.name + "-backend:local"}
                }
            }
        )
        settings = pilot.MediaProject("signatures", None, False)
        with self.assertRaisesRegex(RuntimeError, "Missing Go Media"):
            await settings.prepare_images(stack, ["web"])
        stack.compose.assert_awaited_once_with("config", "--format", "json")

    async def test_cannot_pause_a_non_disposable_service(self):
        stack = SimpleNamespace(name="simplechat", compose=AsyncMock())
        with self.assertRaises(RuntimeError):
            async with outage(stack, "media", pause=True):
                self.fail("Unexpected service access")
        stack.compose.assert_not_awaited()

    async def test_premature_cleanup_fails_even_after_successful_downloads(self):
        db = AsyncMock()
        db.fetch.return_value = [
            {
                "id": "a",
                "copy_from": None,
                "digest": pilot.CONTROL.digest,
                "input_removed": True,
            }
        ]
        stack = AsyncMock()
        stack.drain.return_value = {}
        stack.compose.return_value = "\n".join(f"delivery.dlq.v1:{i}:0" for i in range(3))
        stack.databases = {"media": AsyncMock()}
        stack.databases["media"].fetch.return_value = [{"id": "a", "kind": "media.ready"}]
        upload = workload.Upload(pilot.CONTROL, {"asset_id": "a", "upload_id": "u"})
        with patch.object(pilot, "list_objects", return_value={}):
            with self.assertRaisesRegex(RuntimeError, "Staging cleanup"):
                await pilot.verify_results(SimpleNamespace(db=db), stack, [upload], set())


class SignedUpload(unittest.IsolatedAsyncioTestCase):
    origin = "https://localhost:7123"
    data = (
        {200: {"Authorization": "Bearer test"}, 201: {}},
        ["", "room"],
        [],
        {(1, 200): "membership"},
    )
    conditional = {"If-None-Match": "*"}

    def client(self, http):
        return workload.Client(http, self.data, None, None, "localhost:7123")

    async def test_signed_url_is_verbatim_and_contains_no_session_credentials(self):
        expected = self.origin + "/simplechat-media/incoming/test?X-Amz-Signature=A%2Fb%3D"
        calls = []

        def reply(request):
            calls.append(request.method)
            if request.url.path == "/v1/uploads":
                self.assertEqual(json.loads(request.content)["size"], len(pilot.CONTROL.data))
                return httpx.Response(
                    201,
                    json={
                        "put_url": expected,
                        "headers": self.conditional,
                        "upload_id": "test",
                        "asset_id": "a",
                    },
                )
            if request.method == "PUT":
                self.assertEqual(str(request.url), expected)
                self.assertEqual(request.content, pilot.CONTROL.data)
                self.assertNotIn("Authorization", request.headers)
                self.assertEqual(request.headers["If-None-Match"], "*")
                return httpx.Response(200)
            self.assertIn("Authorization", request.headers)
            return httpx.Response(
                200,
                json={
                    "asset_id": "a",
                    "status": "ready" if request.method == "GET" else "processing",
                },
            )

        async with httpx.AsyncClient(
            base_url=self.origin, transport=httpx.MockTransport(reply)
        ) as http:
            row = await self.client(http).upload(pilot.CONTROL)
        self.assertEqual(row.polls, 1)
        self.assertEqual(calls, ["POST", "PUT", "POST", "GET"])

    async def test_unsafe_grants_are_never_used(self):
        for origin, headers in (("https://remote", self.conditional), (self.origin, {})):

            def reply(request, origin=origin, headers=headers):
                self.assertEqual(request.method, "POST")
                return httpx.Response(
                    201,
                    json={
                        "put_url": origin + "/simplechat-media/incoming/test?s=1",
                        "headers": headers,
                        "upload_id": "test",
                    },
                )

            async with httpx.AsyncClient(
                base_url=self.origin, transport=httpx.MockTransport(reply)
            ) as http:
                with self.assertRaises(RuntimeError):
                    await self.client(http).upload(pilot.CONTROL)
