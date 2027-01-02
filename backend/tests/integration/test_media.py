"""Exercise upload, scan, attachment permissions and cleanup with an isolated S3 bucket."""

import asyncio
import os
import subprocess
from datetime import UTC, datetime
from io import BytesIO
from typing import Any
from uuid import uuid4

import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from simplechat.bootstrap.media import reconcile
from simplechat.media.infrastructure.storage import Storage
from tests.integration import test_api
from tests.integration.stack import media_consumer
from tests.integration.test_api import Session, auth
from tests.integration.test_groups import account, group, items, join, membership

pytestmark = pytest.mark.integration
api = test_api.api
users = test_api.users
admin = test_api.admin


def picture() -> bytes:
    buffer = BytesIO()
    image = Image.new("RGB", (75, 126), "teal")
    exif = Image.Exif()
    exif[270] = "private metadata"
    image.save(buffer, "JPEG", exif=exif)
    return buffer.getvalue()


@pytest.fixture
def objects(monkeypatch: pytest.MonkeyPatch) -> Storage:
    if not os.getenv("SIMPLECHAT_TEST_S3"):
        pytest.skip("Set SIMPLECHAT_TEST_S3 on an isolated MinIO and ClamAV installation")
    monkeypatch.setenv("SIMPLECHAT_S3_PUBLIC_ENDPOINT", os.environ["SIMPLECHAT_S3_ENDPOINT"])
    storage = Storage.from_env()
    assert storage
    storage.init()
    return storage


async def test_worker_skips_locked_job_and_resumes_after_unlock(
    objects, cluster, go_binaries, monkeypatch
):
    """A second worker owns the oldest row and no local Kafka signal is coming."""
    monkeypatch.setenv("SIMPLECHAT_TEST_MEDIA_GO", go_binaries["SIMPLECHAT_TEST_MEDIA_GO"])
    media = cluster.engines["media"]
    locked, ready, later = uuid4(), uuid4(), uuid4()
    async with media.begin() as conn:
        await conn.exec_driver_sql(
            """
            INSERT INTO media_jobs(id,kind,payload,available_at)
            SELECT id, 'media.delete',
                jsonb_build_object('upload_id',gen_random_uuid(),'private',false,'incoming',true),
                due
            FROM (VALUES ($1::uuid,now()-interval '2 seconds'),($2::uuid,now()),
                         ($3::uuid,now()+interval '15 minutes')) AS jobs(id,due)
            """,
            (locked, ready, later),
        )

    async def wait_for_job(target):
        async with media.connect() as conn:
            while True:
                result = await conn.exec_driver_sql(
                    "SELECT id FROM media_jobs WHERE kind='media.deleted'"
                )
                completed = set(result.scalars())
                if target in completed:
                    return completed
                await asyncio.sleep(0.05)

    async with media.connect() as lock:
        await lock.exec_driver_sql("SELECT id FROM media_jobs WHERE id=$1 FOR UPDATE", (locked,))
        async with media_consumer(cluster.go_media_url), asyncio.timeout(10):
            assert await wait_for_job(ready) == {ready}
            await lock.rollback()
            assert await wait_for_job(locked) == {ready, locked}


async def upload(
    api: AsyncClient,
    headers: dict[str, str],
    chat: dict[str, Any] | None,
    data: bytes,
    kind: str = "photo",
    name: str = "море.jpg",
    mime: str = "image/jpeg",
) -> dict[str, Any]:
    body = {
        "chat_id": chat["chat_id"] if chat else None,
        "size": len(data),
        "name": name,
        "mime": mime,
        "kind": kind,
    }
    grant = (await api.post("uploads", headers=headers, json=body)).raise_for_status().json()
    path = "uploads/" + grant["upload_id"]
    assert (await api.post(path + "/complete", headers=headers)).status_code == 409
    async with AsyncClient(trust_env=False) as direct:
        first = await direct.put(grant["put_url"], headers=grant["headers"], content=data)
        assert first.status_code == 200
        assert (
            await direct.put(grant["put_url"], headers=grant["headers"], content=b"replacement")
        ).status_code == 412
    for _ in range(2):
        state = (await api.post(path + "/complete", headers=headers)).raise_for_status().json()
    async with asyncio.timeout(25):
        while state["status"] == "processing":
            await asyncio.sleep(0.2)
            state = (await api.get(path, headers=headers)).raise_for_status().json()
    assert state["status"] == "ready", state
    return grant


async def test_saved_attachment_access(objects, api, users, monkeypatch):
    from tests.integration.test_message_actions import send

    monkeypatch.setenv("SIMPLECHAT_SAVED_MESSAGES", "1")
    alice, bob = users
    saved = (await api.post("chats/saved", headers=auth(alice))).raise_for_status().json()
    denied = await api.post(
        "uploads",
        headers=membership(bob, saved),
        json={
            "chat_id": saved["chat_id"],
            "size": len(picture()),
            "name": "note.jpg",
            "mime": "image/jpeg",
            "kind": "photo",
        },
    )
    assert denied.status_code == 404
    grant = await upload(api, membership(alice, saved), saved, picture())
    note = await send(
        api,
        alice,
        saved,
        {"kind": "photo", "asset_id": grant["asset_id"], "client_message_id": str(uuid4())},
    )
    for variant in ["preview", "content"]:
        path = "messages/" + note["message_id"] + "/attachment?variant=" + variant
        assert (await api.get(path, headers=auth(bob))).status_code == 404
        assert (await api.get(path, headers=auth(alice))).raise_for_status().content


async def test_history_preview_revocation_rejoin_and_cleanup(
    objects: Storage, api: AsyncClient, users: tuple[Session, Session], engine: AsyncEngine, app
) -> None:
    alice, bob = users
    chat = await group(api, alice)
    base = f"chats/{chat['chat_id']}"
    owner = membership(alice, chat)
    grant = await upload(api, owner, chat, picture())
    body = {
        "kind": "photo",
        "asset_id": grant["asset_id"],
        "caption": "Привет",
        "client_message_id": str(uuid4()),
    }

    async def publish(command: dict[str, Any]):
        return await api.post(base + "/messages", headers=owner, json=command)

    results = await asyncio.gather(
        publish(body), publish(dict(body, client_message_id=str(uuid4())))
    )
    assert sorted(r.status_code for r in results) == [201, 409]
    original = next(r for r in results if r.is_success).json()
    body["client_message_id"] = original["client_message_id"]
    path = "messages/" + original["message_id"]
    assert original["attachment"]["height"] == 126
    assert (await api.get(path + "/attachment", headers=auth(bob))).status_code == 404
    joined = await join(api, alice, chat, bob)
    for variant in ("preview", "content"):
        photo = (
            await api.get(path + "/attachment?variant=" + variant, headers=auth(bob))
        ).raise_for_status()
        assert Image.open(BytesIO(photo.content)).size == (75, 126)
        assert b"private metadata" not in photo.content
    assert (
        await api.put(path + "/reactions/like", headers=membership(bob, joined))
    ).status_code == 200
    updated = (
        (await api.patch(path, headers=owner, json={"caption": None, "expected_version": 1}))
        .raise_for_status()
        .json()
    )
    assert updated["text"] == "" and updated["attachment"] == original["attachment"]
    assert updated["reactions"][0]["count"] == 1
    assert (await publish(body)).json() == updated
    stale = await upload(api, membership(bob, joined), chat, picture())
    assert (await api.delete(base + "/members/" + account(bob), headers=owner)).status_code == 204
    for variant in ("preview", "content"):
        assert (
            await api.get(path + "/attachment?variant=" + variant, headers=auth(bob))
        ).status_code == 404
    back = await join(api, alice, chat, bob)
    denied = await api.post(
        base + "/messages",
        headers=membership(bob, back),
        json=dict(body, asset_id=stale["asset_id"], client_message_id=str(uuid4())),
    )
    assert denied.status_code == 409 and denied.json()["code"] == "stale_membership"
    marker = (await api.delete(path, headers=owner)).raise_for_status().json()
    assert "attachment" not in marker and not marker["text"] and not marker["reactions"]
    for variant in ("preview", "content"):
        assert (
            await api.get(path + "/attachment?variant=" + variant, headers=auth(bob))
        ).status_code == 404
    assert (await publish(body)).json() == marker
    db = async_sessionmaker(engine)
    # Advance upload ages in Chat so SQL triggers and application time agree.
    async with engine.begin() as conn:
        await conn.exec_driver_sql(
            "UPDATE media_assets SET created_at=created_at-interval '2 days', available_at=now()"
        )
    await reconcile(db, datetime.now(UTC))
    async with asyncio.timeout(10):
        while objects.size("incoming/" + stale["upload_id"]) or objects.size(
            f"objects/{grant['asset_id']}/content"
        ):
            await app.broker.drain(app.cluster)
            await asyncio.sleep(0.05)
    for variant in ("preview", "content", "source"):
        assert objects.size(f"objects/{grant['asset_id']}/{variant}") is None
    assert objects.size("incoming/" + stale["upload_id"]) is None


async def video_clip() -> bytes:
    return await asyncio.to_thread(
        subprocess.check_output,
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=size=128x96:rate=5",
            "-t",
            "1",
            "-c:v",
            "libx264",
            "-movflags",
            "frag_keyframe+empty_moov",
            "-f",
            "mp4",
            "pipe:1",
        ],
    )


async def test_range_download_cancel_avatar_and_original_document(
    objects: Storage, api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, bob = users
    chat = await group(api, alice)
    base = f"chats/{chat['chat_id']}"
    owner = membership(alice, chat)
    avatar = await upload(api, owner, chat, picture(), "avatar")
    assert (
        await api.put(base + "/avatar", headers=owner, json={"asset_id": avatar["asset_id"]})
    ).status_code == 204
    assert (await items(api, alice))[0]["avatar_id"] == avatar["asset_id"]
    assert (await api.get(base + "/avatar", headers=auth(bob))).status_code == 404
    image = (await api.get(base + "/avatar", headers=auth(alice))).raise_for_status()
    assert Image.open(BytesIO(image.content)).size == (512, 512)
    for kind, name, mime, data in (
        ("file", "текст.txt", "text/plain", "Летнее море".encode()),
        ("file", "данные", "application/octet-stream", b"\x00\xffraw"),
        ("file", "чертёж.svg", "image/svg+xml", b"<svg/>"),
        ("file", "index.html", "text/html", b"<h1>download only</h1>"),
        ("video", "clip.mp4", "video/mp4", await video_clip()),
    ):
        grant = await upload(api, owner, chat, data, kind, name, mime)
        body = {"kind": kind, "client_message_id": str(uuid4()), "asset_id": grant["asset_id"]}
        message = (
            (await api.post(base + "/messages", headers=owner, json=body)).raise_for_status().json()
        )
        path = "messages/" + message["message_id"]
        url = path + "/attachment"
        full = (await api.get(url, headers=owner)).raise_for_status()
        assert (await api.delete("uploads/" + grant["upload_id"], headers=owner)).status_code == 409
        if kind == "file":
            assert message["attachment"]["name"] == name
            assert message["attachment"]["mime"] == "application/octet-stream"
            assert not message["attachment"]["has_preview"]
            assert full.headers["content-type"] == "application/octet-stream"
            assert full.headers["x-content-type-options"] == "nosniff"
            assert full.content == data and full.headers["content-disposition"].startswith(
                "attachment;"
            )
            assert (await api.get(url + "?variant=preview", headers=owner)).status_code == 404
        else:
            assert (await api.get(url + "?variant=preview", headers=owner)).status_code == 200
            part = await api.get(url, headers={**owner, "Range": "bytes=2-11"})
            assert part.status_code == 206 and part.content == full.content[2:12]
            assert part.headers["content-range"] == f"bytes 2-11/{len(full.content)}"
            assert (
                await api.get(url, headers={**owner, "Range": "bytes=-12"})
            ).content == full.content[-12:]
            assert (await api.get(url, headers={**owner, "Range": "bytes=99-3"})).status_code == 416
        assert (await api.delete(path, headers=owner)).status_code == 200
        assert (await api.get(url, headers={**owner, "Range": "bytes=0-9"})).status_code == 404
    abandoned = await upload(api, owner, chat, picture())
    assert (await api.delete("uploads/" + abandoned["upload_id"], headers=owner)).status_code == 204
    assert (
        await api.post(
            base + "/messages",
            headers=owner,
            json={
                "kind": "photo",
                "client_message_id": str(uuid4()),
                "asset_id": abandoned["asset_id"],
            },
        )
    ).status_code == 409


async def test_catalogue_and_sticker_actions(
    api: AsyncClient, users: tuple[Session, Session]
) -> None:
    alice, bob = users
    chat = await group(api, alice)
    owner = membership(alice, chat)
    stickers = (await items(api, alice, "sticker-packs"))[0]["stickers"]
    for entry in stickers:
        png = (await api.get("stickers/" + entry["sticker_id"])).raise_for_status().content
        assert Image.open(BytesIO(png)).mode == "RGBA"
    url = f"chats/{chat['chat_id']}/messages"
    body = {
        "kind": "sticker",
        "client_message_id": str(uuid4()),
        "sticker_id": stickers[0]["sticker_id"],
    }
    assert (
        await api.post(url, headers=owner, json=dict(body, sticker_id="missing"))
    ).status_code == 404
    sent = (await api.post(url, headers=owner, json=body)).raise_for_status().json()
    assert not sent["can_edit"] and sent["sticker_id"] == body["sticker_id"]
    path = "messages/" + sent["message_id"]
    assert (
        await api.patch(path, headers=owner, json={"expected_version": 1, "caption": "нет"})
    ).status_code == 422
    assert (await api.put(path + "/reactions/fire", headers=owner)).status_code == 200
    assert "sticker_id" not in (await api.delete(path, headers=owner)).raise_for_status().json()
    assert (await api.post(url, headers=owner, json=body)).json()["deleted_at"]


@pytest.mark.parametrize("kind", ["photo", "video", "file"])
async def test_attachment_reply_keeps_ready_upload_on_rejected_target(
    objects: Storage, api: AsyncClient, users: tuple[Session, Session], kind: str
) -> None:
    alice, _ = users
    chat = await group(api, alice)
    owner = membership(alice, chat)
    if kind == "video":
        grant = await upload(api, owner, chat, await video_clip(), kind, "clip.mp4", "video/mp4")
    elif kind == "file":
        grant = await upload(api, owner, chat, b"notes", kind, "notes.txt", "text/plain")
    else:
        grant = await upload(api, owner, chat, picture())
    payload = {"kind": kind, "asset_id": grant["asset_id"]}
    if kind == "photo":
        payload["caption"] = "🌊" * 160 + " за пределами цитаты"
    await check_media_reply(api, users, chat, payload)


async def test_sticker_reply(api: AsyncClient, users: tuple[Session, Session]) -> None:
    alice, _ = users
    chat = await group(api, alice)
    stickers = (await items(api, alice, "sticker-packs"))[0]["stickers"]
    payload = {"kind": "sticker", "sticker_id": stickers[0]["sticker_id"]}
    await check_media_reply(api, users, chat, payload)


async def check_media_reply(
    api: AsyncClient, users: tuple[Session, Session], chat: dict[str, Any], payload: dict[str, str]
) -> None:
    alice, bob = users
    owner = membership(alice, chat)
    peer = membership(bob, await join(api, alice, chat, bob))
    url = f"chats/{chat['chat_id']}/messages"

    async def question(text: str) -> dict[str, Any]:
        body = {"kind": "text", "text": text, "client_message_id": str(uuid4())}
        return (await api.post(url, headers=peer, json=body)).raise_for_status().json()

    obsolete = await question("Где?")
    original = await question("Покажешь?")
    deleted = await api.delete("messages/" + obsolete["message_id"], headers=peer)
    marker = deleted.raise_for_status().json()
    for target, status, code in (
        (str(uuid4()), 404, "message_not_found"),
        (obsolete["message_id"], 409, "reply_target_deleted"),
    ):
        rejected = dict(payload, client_message_id=str(uuid4()), reply_to_message_id=target)
        error = await api.post(url, headers=owner, json=rejected)
        assert error.status_code == status and error.json()["code"] == code

    # Neither rejection should consume an upload or advance the conversation sequence.
    command = dict(
        payload, client_message_id=str(uuid4()), reply_to_message_id=original["message_id"]
    )
    sent = await api.post(url, headers=owner, json=command)
    assert sent.status_code == 201
    media = sent.json()
    assert int(media["created_seq"]) == int(marker["updated_seq"]) + 1
    if "asset_id" in payload:
        assert media["attachment"]["asset_id"] == payload["asset_id"]
    else:
        assert media["sticker_id"] == payload["sticker_id"]
    fields = ("message_id", "created_seq", "updated_seq", "sender_id", "kind", "author", "text")
    assert media["reply_to"] == {key: original[key] for key in fields}
    replay = await api.post(url, headers=owner, json=command)
    assert replay.status_code == 200 and replay.json() == media
    for target_id in (media["message_id"], None):
        changed = dict(command, reply_to_message_id=target_id)
        conflict = await api.post(url, headers=owner, json=changed)
        assert conflict.status_code == 409 and conflict.json()["code"] == "idempotency_conflict"

    # A reply to a reply quotes only the immediate parent, never the asset or sticker ID.
    followup = {
        "kind": "text",
        "text": "Спасибо!",
        "client_message_id": str(uuid4()),
        "reply_to_message_id": media["message_id"],
    }
    response = (await api.post(url, headers=peer, json=followup)).raise_for_status().json()
    quote = {key: media[key] for key in fields}
    quote["text"] = payload.get("caption", "")[:160]
    assert response["reply_to"] == quote
    path = "messages/" + media["message_id"]
    if "asset_id" in payload:
        edit = {"expected_version": 1, "caption": "Обновлённая подпись"}
        updated = (await api.patch(path, headers=owner, json=edit)).raise_for_status().json()
        assert updated["reply_to"] == media["reply_to"]
        quote.update(text=edit["caption"], updated_seq=updated["updated_seq"])
        [latest] = await items(api, bob, url + "?limit=1")
        assert latest["reply_to"] == quote

    deleted = await api.delete("messages/" + original["message_id"], headers=peer)
    marker = deleted.raise_for_status().json()
    tombstone = ("message_id", "created_seq", "updated_seq", "deleted_at")
    replay = await api.post(url, headers=owner, json=command)
    assert replay.status_code == 200 and replay.json()["message_id"] == media["message_id"]
    assert replay.json()["reply_to"] == {key: marker[key] for key in tombstone}

    removed = (await api.delete(path, headers=owner)).raise_for_status().json()
    assert "reply_to" not in removed
    replay = await api.post(url, headers=peer, json=followup)
    assert replay.status_code == 200 and replay.json()["message_id"] == response["message_id"]
    assert replay.json()["reply_to"] == {key: removed[key] for key in tombstone}


async def voice_clip() -> bytes:
    return await asyncio.to_thread(
        subprocess.check_output,
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=mono",
            "-t",
            "1.5",
            "-c:a",
            "libopus",
            "-f",
            "webm",
            "pipe:1",
        ],
    )


@pytest.fixture
def voice_enabled(monkeypatch):
    # Inbox advertises capabilities captured at process startup.
    monkeypatch.setenv("SIMPLECHAT_VOICE_MESSAGES", "1")


async def test_voice_roundtrip_and_legacy_history(
    voice_enabled, objects: Storage, api: AsyncClient, users, monkeypatch
):
    alice, bob = users
    chat = await group(api, alice)
    base = f"chats/{chat['chat_id']}/messages"
    owner = membership(alice, chat)
    data = await voice_clip()
    monkeypatch.delenv("SIMPLECHAT_VOICE_MESSAGES", raising=False)
    request = {
        "chat_id": chat["chat_id"],
        "name": "voice.webm",
        "size": len(data),
        "kind": "voice",
        "mime": "audio/webm",
    }
    assert (await api.post("uploads", headers=owner, json=request)).status_code == 403
    monkeypatch.setenv("SIMPLECHAT_VOICE_MESSAGES", "1")
    assert (await api.get("chats", headers=auth(alice))).json()["capabilities"]["voice_messages"]
    grant = await upload(api, owner, chat, data, "voice", "voice.webm", "audio/webm")
    command = {"kind": "voice", "asset_id": grant["asset_id"], "client_message_id": str(uuid4())}

    async def send(**changes):
        return await api.post(base, headers=owner, json=command | changes)

    assert (await send(caption="no")).status_code == 422
    assert (await send(kind="file")).status_code == 404
    sent = (await send()).raise_for_status().json()
    assert sent["kind"] == "file" and not sent["can_edit"] and sent["text"] == ""
    file = sent["attachment"]
    assert file["voice"] and file["duration"] == pytest.approx(1.5, abs=0.05)
    assert file["waveform"] == [0] * 48 and file["name"] == "voice.m4a"
    path = "messages/" + sent["message_id"]
    assert (await api.get(path + "/attachment", headers=auth(bob))).status_code == 404
    await join(api, alice, chat, bob)
    monkeypatch.delenv("SIMPLECHAT_VOICE_MESSAGES")
    assert (await send()).json() == sent
    assert (await api.get(base, headers=auth(bob))).json()["items"][0]["attachment"] == file
    stream = (await api.get(path + "/attachment", headers=auth(bob))).raise_for_status()
    assert stream.content[4:8] == b"ftyp" and stream.headers["content-type"] == "audio/mp4"
    assert (
        await api.patch(path, headers=owner, json={"caption": "test", "expected_version": 1})
    ).status_code == 422
    answer = (
        (
            await api.post(
                base,
                headers=owner,
                json={
                    "kind": "text",
                    "text": "ok",
                    "reply_to_message_id": sent["message_id"],
                    "client_message_id": str(uuid4()),
                },
            )
        )
        .raise_for_status()
        .json()
    )
    assert (
        answer["reply_to"]["kind"] == "file" and answer["reply_to"]["text"] == "Голосовое сообщение"
    )
    assert "attachment" not in (await api.delete(path, headers=owner)).raise_for_status().json()
    assert (await api.get(path + "/attachment", headers=auth(bob))).status_code == 404


@pytest.fixture
def forwarding_enabled(monkeypatch):
    # Set this before the app fixture starts the writer process.
    monkeypatch.setenv("SIMPLECHAT_FORWARDING", "1")


@pytest.mark.usefixtures("forwarding_enabled")
@pytest.mark.parametrize("kind", ["photo", "file", "voice", "video"])
async def test_forward_attachment_is_independent(objects, app, api, users, monkeypatch, kind):
    from tests.integration.test_forwarding import forward, forwarding_disabled
    from tests.integration.test_message_actions import send

    alice, bob = users
    source = await group(api, alice)
    target = await group(api, alice)
    await join(api, alice, target, bob)
    owner = membership(alice, source)
    if kind == "voice":
        monkeypatch.setenv("SIMPLECHAT_VOICE_MESSAGES", "1")
        data = await voice_clip()
        grant = await upload(api, owner, source, data, kind, "voice.webm", "audio/webm")
    elif kind == "video":
        grant = await upload(api, owner, source, await video_clip(), kind, "clip.mp4", "video/mp4")
    elif kind == "file":
        grant = await upload(api, owner, source, b"hello", kind, "file.txt", "text/plain")
    else:
        grant = await upload(api, owner, source, picture())
    body = {"kind": kind, "asset_id": grant["asset_id"], "client_message_id": str(uuid4())}
    if kind != "voice":
        body["caption"] = "Caption"
    row = await send(api, alice, source, body)
    req = forward(source, row)

    async def publish():
        return await api.post(
            f"chats/{target['chat_id']}/messages", headers=membership(alice, target), json=req
        )

    first = await publish()
    assert first.status_code == 202 and first.json()["status"] == "preparing"
    async with forwarding_disabled(app, monkeypatch):
        assert (await publish()).status_code == 403
    conflict = await api.post(
        f"chats/{target['chat_id']}/messages",
        headers=membership(alice, target),
        json={"client_message_id": req["client_message_id"], "kind": "text", "text": "collision"},
    )
    assert conflict.status_code == 409
    async with asyncio.timeout(25):
        while (result := await publish()).status_code == 202:  # noqa: ASYNC110
            await asyncio.sleep(0.2)
    assert result.status_code == 201
    copied = result.json()
    assert copied["attachment"]["asset_id"] != grant["asset_id"]
    assert copied["attachment"] | {"asset_id": grant["asset_id"]} == row["attachment"]
    assert copied.get("caption") == row.get("caption") and copied["kind"] == row["kind"]
    assert not copied["can_edit"]
    assert (await publish()).json() == copied
    (
        await api.delete("messages/" + row["message_id"], headers=membership(alice, source))
    ).raise_for_status()
    if kind == "video":
        part = await api.get(
            "messages/" + copied["message_id"] + "/attachment",
            headers={**auth(bob), "Range": "bytes=2-11"},
        )
        assert part.status_code == 206 and len(part.content) == 10
    for variant in ["preview", "content"] if kind in ("video", "photo") else ["content"]:
        response = await api.get(
            "messages/" + copied["message_id"] + "/attachment?variant=" + variant, headers=auth(bob)
        )
        assert response.status_code == 200 and response.content
        if kind == "voice":
            assert response.headers["content-type"] == "audio/mp4"
            assert response.content[4:8] == b"ftyp"
        elif kind == "file":
            assert response.content == b"hello"
