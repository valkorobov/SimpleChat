"""Synthetic, reproducible inputs and public API clients for the Media pilot."""

import asyncio
import hashlib
import random
import subprocess
from dataclasses import dataclass, field
from functools import cached_property
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic as clock
from uuid import uuid4

from PIL import Image
from reads import require
from run import Load, summary

MIB = 1024**2
POLL = 0.050
BINARY = "application/octet-stream"


@dataclass(frozen=True)
class Sample:
    kind: str
    name: str
    mime: str
    data: bytes = field(repr=False)

    @cached_property
    def digest(self):
        return hashlib.sha256(self.data).hexdigest()


def binary(index, mib):
    data = random.Random(f"simplechat-media-{index}").randbytes(mib * MIB)
    return Sample("file", f"fixture-{index}.bin", BINARY, data)


def photo(index):
    # Synthetic colour detail and gradients, with 4,000 × 3,000 decoded pixels.
    data = random.Random(index).randbytes(400 * 300 * 3)
    image = Image.frombytes("RGB", (400, 300), data).resize((4000, 3000), Image.Resampling.BICUBIC)
    out = BytesIO()
    image.save(out, format="JPEG", quality=88)
    return Sample("photo", f"image-{index}.jpg", "image/jpeg", out.getvalue())


def av(index, kind):
    if kind == "video":
        source = "testsrc2=size=1280x720:rate=24:duration=5"
        options = [
            "-vf",
            f"hue=h={index * 17}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
        ]
        suffix, mime = ".mp4", "video/mp4"
    else:
        source = f"sine=frequency={330 + 20 * index}:sample_rate=48000:duration=15"
        suffix, mime, codec = (
            (".webm", "audio/webm", "libopus") if index % 2 else (".m4a", "audio/mp4", "aac")
        )
        options = ["-c:a", codec, "-b:a", "48k"]
    with TemporaryDirectory(prefix="sc-media-") as directory:
        path = Path(directory) / f"{kind}-{index}{suffix}"
        subprocess.run(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                "-nostdin",
                "-f",
                "lavfi",
                "-i",
                source,
                "-fflags",
                "+bitexact",
                "-flags",
                "+bitexact",
                *options,
                "-threads",
                "1",
                str(path),
            ],
            check=True,
            timeout=60,
        )
        return Sample(kind, path.name, mime, path.read_bytes())


def corpus(quick, selected):
    groups = {}
    if {"single", "parallel", "mixed"} & selected:
        # Distinct inputs in each 10-object cycle. Use the same order in every arm.
        batch = []
        for i in range(1 if quick else 10):
            batch.extend(
                [
                    binary(i * 4, 1),
                    photo(i * 3),
                    av(i * 2, "voice"),
                    binary(i * 4 + 1, 10),
                    photo(i * 3 + 1),
                    av(i, "video"),
                    binary(i * 4 + 2, 1),
                    av(i * 2 + 1, "voice"),
                    photo(i * 3 + 2),
                    binary(i * 4 + 3, 10),
                ]
            )
        groups["batch"] = batch
    if "large" in selected:
        groups["large"] = [binary(100 + i, 100) for i in range(1 if quick else 3)]
    if "burst" in selected:
        groups["burst"] = [binary(200 + i, 10) for i in range(4)]
    if {"copy", "cancel"} & selected:
        groups["source"] = [binary(300, 1), photo(300)]
    return groups


def manifest(groups):
    return {
        label: [
            {
                "name": file.name,
                "size": len(file.data),
                "mime": file.mime,
                "sha256": file.digest,
            }
            for file in batch
        ]
        for label, batch in groups.items()
    }


@dataclass
class Upload:
    sample: Sample
    grant: dict = field(repr=False)
    message_id: str | None = None
    put: float = 0
    ready: float = 0
    total: float = 0
    polls: int = 0
    client: int = 0

    @property
    def asset(self):
        return self.grant["asset_id"]


def check(response, *expected):
    # Signed MinIO URLs and session headers must not appear in reports or exceptions.
    if response.status_code not in expected:
        raise RuntimeError(f"Media {response.request.method} returned HTTP {response.status_code}")
    return response


class Client:
    def __init__(self, http, data, db, tls, endpoint, index=0):
        self.http, self.data, self.db, self.tls, self.endpoint = (
            http,
            data,
            db,
            tls,
            endpoint,
        )
        headers, chats, _, members = data
        self.index = index
        self.user, i = 200 + index * 2, 1 + index
        self.chat = chats[i]
        self.headers = headers[self.user] | {"X-Membership-Id": str(members[i, self.user])}
        self.reader = headers[self.user + 1]
        self.origin = "https://" + endpoint

    def peer(self, index):
        return Client(self.http, self.data, self.db, self.tls, self.endpoint, index)

    async def start(self, sample):
        body = {
            "kind": sample.kind,
            "name": sample.name,
            "size": len(sample.data),
            "mime": sample.mime,
        }
        if sample.kind != "avatar":
            body["chat_id"] = self.chat
        headers = self.headers if sample.kind != "avatar" else self.data[0][self.user]
        result = await self.http.post("/v1/uploads", headers=headers, json=body)
        grant = check(result, 201).json()
        expected = self.origin + "/simplechat-media/incoming/" + grant["upload_id"] + "?"
        require(grant["put_url"].startswith(expected), "Unexpected upload destination")
        require(grant["headers"] == {"If-None-Match": "*"}, "Expected a conditional PUT")
        return grant

    async def put(self, grant, sample):
        response = await self.http.put(
            grant["put_url"], headers=grant["headers"], content=sample.data
        )
        check(response, 200)

    async def complete(self, grant):
        path = f"/v1/uploads/{grant['upload_id']}/complete"
        return check(await self.http.post(path, headers=self.headers), 200).json()

    async def wait(self, grant, record=None):
        path = f"/v1/uploads/{grant['upload_id']}"
        async with asyncio.timeout(240):
            while True:
                await asyncio.sleep(POLL)
                response = check(await self.http.get(path, headers=self.headers), 200).json()
                if record:
                    record.polls += 1
                require(
                    response["asset_id"] == grant["asset_id"],
                    "Unexpected upload result",
                )
                if response["status"] != "processing":
                    return response

    async def upload(self, sample):
        start = clock()
        grant = await self.start(sample)
        record = Upload(sample, grant, client=self.index)
        before = clock()
        await self.put(grant, sample)
        complete = clock()
        state = await self.complete(grant)
        if state["status"] == "processing":
            state = await self.wait(grant, record)
        now = clock()
        record.put, record.ready, record.total = (
            complete - before,
            now - complete,
            now - start,
        )
        if state["status"] != "ready":
            raise RuntimeError(
                f"Upload {sample.name} failed: {state['status']} {state.get('reason')}"
            )
        return record

    async def attach(self, upload):
        response = await self.http.post(
            f"/v1/chats/{self.chat}/messages",
            headers=self.headers,
            json={
                "kind": upload.sample.kind,
                "asset_id": upload.asset,
                "client_message_id": str(uuid4()),
            },
        )
        item = check(response, 201).json()
        attachment = item["attachment"]
        require(attachment["asset_id"] == upload.asset, "Unexpected attachment")
        if upload.sample.kind == "voice":
            require(
                attachment["voice"] and len(attachment["waveform"]) == 48,
                "Invalid voice metadata",
            )
        upload.message_id = item["message_id"]
        return upload.message_id

    async def download(self, upload, *, reader=None, preview=False):
        path = f"/v1/messages/{upload.message_id}/attachment" + (
            "?variant=preview" if preview else ""
        )
        digest, size = hashlib.sha256(), 0
        async with self.http.stream("GET", path, headers=reader or self.reader) as response:
            check(response, 200)
            async for chunk in response.aiter_raw():
                digest.update(chunk)
                size += len(chunk)
            require(
                size > 0 and size == int(response.headers["content-length"]),
                "Bad attachment size",
            )
            if upload.sample.kind == "file":
                require(
                    digest.hexdigest() == upload.sample.digest,
                    "Original content changed",
                )
            if preview:
                require(
                    response.headers["content-type"] == "image/jpeg",
                    "Unexpected preview",
                )
        return digest.hexdigest()

    async def verify(self, upload):
        await self.attach(upload)
        await self.download(upload)
        received = clock()
        for variant in (
            ["", "?variant=preview"] if upload.sample.kind in ("photo", "video") else [""]
        ):
            path = f"/v1/messages/{upload.message_id}/attachment" + variant
            check(await self.http.get(path, headers=self.data[0][299]), 404)
            if variant:
                await self.download(upload, preview=True)
        return received

    async def forward(self, source):
        # The target is a different direct chat. Retry the same client ID until the copy is ready.
        headers, chats, _, members = self.data
        target = 51
        path = f"/v1/chats/{chats[target]}/messages"
        actor = headers[200] | {"X-Membership-Id": str(members[target, 200])}
        body = {
            "client_message_id": str(uuid4()),
            "kind": "forward",
            "source_chat_id": self.chat,
            "source_membership_id": str(members[1, 200]),
            "source_message_id": source.message_id,
            "source_content_version": 1,
        }
        start = clock()
        first = await self.http.post(path, headers=actor, json=body)
        check(first, 202)
        async with asyncio.timeout(90):
            while True:
                await asyncio.sleep(POLL)
                result = await self.http.post(path, headers=actor, json=body)
                if result.status_code != 202:
                    item = check(result, 201).json()
                    return Upload(
                        source.sample,
                        {"asset_id": item["attachment"]["asset_id"]},
                        item["message_id"],
                        total=clock() - start,
                    )

    async def cancel(self, upload):
        before = clock()
        check(
            await self.http.delete(
                f"/v1/uploads/{upload.grant['upload_id']}", headers=self.headers
            ),
            204,
        )
        async with asyncio.timeout(60):
            while not await self.db.fetchval(  # noqa: ASYNC110 - deletion commits in Chat
                "SELECT removed AND status='cancelled' FROM media_assets WHERE id=$1",
                upload.asset,
            ):
                await asyncio.sleep(POLL)
        return clock() - before


async def uploads(client, samples, concurrency):
    rows = []

    async def worker(index):
        actor = client.peer(index)
        for sample in samples[index::concurrency]:
            rows.append(await actor.upload(sample))

    async with asyncio.TaskGroup() as tasks:
        for i in range(concurrency):
            tasks.create_task(worker(i))
    return rows


def timings(values):
    values = list(values)
    result = summary(values)
    if values:
        result["max"] = result.pop("p100")
        if len(values) < 20:
            result.pop("p95")
            result.pop("p99")
            result["samples"] = [round(x * 1000, 3) for x in values]
    return result


class ChatTraffic(Load):
    """Use separate WSS peers for the text traffic to avoid mixing in attachment events."""

    async def connect_peers(self):
        for i in range(5, 15):
            await self.connect(self.users[i][1])

    async def text_window(self, seconds):
        self.accepted.clear()
        self.visible.clear()
        self.metrics.clear()
        begin = clock()
        async with asyncio.TaskGroup() as group:
            for seq in range(5 * seconds):
                deadline = begin + seq / 5
                await asyncio.sleep(max(0, deadline - clock()))
                group.create_task(self.send("text", seq, 5 + seq % 10, deadline))
                if seq % 5 == 0:
                    group.create_task(self.api(200, "/chats", label="text.list"))
            await asyncio.sleep(max(0, begin + seconds - clock()))
        async with asyncio.timeout(30):
            while self.accepted.keys() - self.visible.keys() and not self.errors:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        require(
            not self.errors and len(self.accepted) == 5 * seconds,
            "Text workload failed",
        )
        delivery = []
        for key, (_, start, text) in self.accepted.items():
            received, body = self.visible[key]
            require(body == text, "Unexpected received message")
            delivery.append(received - start)
        return {
            "delivery": timings(delivery),
            **{
                name: timings(self.metrics["text." + name]) for name in ("send", "list", "schedule")
            },
        }
