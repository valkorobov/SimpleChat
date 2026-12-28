"""Run inside Identity on a disposable Compose stack after ClamAV is ready.

Creates two synthetic accounts and a private group. The same test exercises
both File Delivery images via Caddy, without importing either implementation.
"""

import json
import os
import secrets
import subprocess
import sys
import time
import traceback
from hashlib import sha256
from io import BytesIO
from uuid import uuid4

import httpx
from PIL import Image

ORIGIN = os.environ["SIMPLECHAT_WEB_ORIGIN"]
ACCESS = "__Host-sc-access"
type Headers = dict[str, str]


def register(api: httpx.Client, code: str, client: str) -> tuple[Headers, str]:
    name = "delivery_" + secrets.token_hex(6)
    headers = {"X-SimpleChat-Client": client}
    if client == "web":
        headers.update({"Origin": ORIGIN, "X-CSRF-Protection": "1"})
    response = api.post(
        "registrations",
        headers=headers,
        json={
            "code": code,
            "login": "private_" + name,
            "password": secrets.token_urlsafe(24),
            "username": name,
            "display_name": name,
        },
    ).raise_for_status()
    session = response.json()
    headers["X-Session-Id"] = session["session_id"]
    if client == "web":
        # Internal Caddy uses HTTP, so pass the Secure access cookie explicitly.
        headers["Cookie"] = ACCESS + "=" + response.cookies[ACCESS]
        api.cookies.clear()
    else:
        headers["Authorization"] = "Bearer " + session["access_token"]
    return headers, session["profile"]["account_id"]


def upload(api, headers, chat_id, kind, name, mime, data):
    request = {"chat_id": chat_id, "kind": kind, "name": name, "mime": mime, "size": len(data)}
    grant = api.post("uploads", headers=headers, json=request).raise_for_status().json()
    signed = httpx.URL(grant["put_url"])
    httpx.put(
        signed.copy_with(scheme="http", host="minio", port=9000),
        headers=grant["headers"] | {"Host": signed.netloc.decode("ascii")},
        content=data,
        trust_env=False,
    ).raise_for_status()
    path = "uploads/" + grant["upload_id"]
    state = api.post(path + "/complete", headers=headers).raise_for_status().json()
    deadline = time.monotonic() + 120
    while state["status"] == "processing" and time.monotonic() < deadline:
        time.sleep(0.5)
        state = api.get(path, headers=headers).raise_for_status().json()
    assert state["status"] == "ready"
    return grant["asset_id"]


def clip(source, *args):
    return subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            source,
            "-t",
            "1.5",
            *args,
            "pipe:1",
        ],
        timeout=30,
    )


def check(api: httpx.Client):
    codes = subprocess.check_output(
        [sys.executable, "-m", "simplechat.cli", "demo-invites"], timeout=30
    )
    first, second = json.loads(codes)["codes"]
    sender, author = register(api, first, "ios")
    viewer, peer = register(api, second, "web")
    group = (
        api.post("chats/group", headers=sender, json={"title": "Media QA"})
        .raise_for_status()
        .json()
    )
    base = "chats/" + group["chat_id"]
    owner = sender | {"X-Membership-Id": group["membership_id"]}

    def publish(kind, name, mime, data):
        asset = upload(api, owner, group["chat_id"], kind, name, mime, data)
        body = {"kind": kind, "asset_id": asset, "client_message_id": str(uuid4())}
        message = api.post(base + "/messages", headers=owner, json=body).raise_for_status().json()
        return "messages/" + message["message_id"]

    def get(path, auth, status=200, **headers):
        r = api.get(path, headers=auth | headers)
        assert r.status_code == status
        # Caddy and the reader both set these response headers.
        assert set(r.headers.get_list("cache-control")) == {"no-store"}
        assert set(r.headers.get_list("x-content-type-options")) == {"nosniff"}
        if status in {200, 206}:
            assert r.headers["cross-origin-resource-policy"] == "same-origin"
            assert len(r.content) == int(r.headers["content-length"]) > 0
        return r

    video = clip(
        "color=size=128x96:rate=5",
        "-c:v",
        "libx264",
        "-movflags",
        "frag_keyframe+empty_moov",
        "-f",
        "mp4",
    )
    message = publish("video", "clip.mp4", "video/mp4", video)
    url = message + "/attachment"
    get(url, viewer, 404)
    invite = (
        api.post(base + "/invites", headers=owner, json={"account_id": peer})
        .raise_for_status()
        .json()
    )
    api.post(f"group-invites/{invite['invite_id']}/accept", headers=viewer).raise_for_status()
    full = get(url, sender)
    assert full.headers["content-type"] == "video/mp4" and full.headers["accept-ranges"] == "bytes"
    assert get(url, viewer).content == full.content
    preview = get(url + "?variant=preview", viewer, Range="bytes=0-1")
    assert preview.headers["content-type"] == "image/jpeg"
    Image.open(BytesIO(preview.content)).verify()
    invalid = get(url + "?variant=bad", sender, 422)
    assert invalid.json() == {"code": "invalid_request"}
    get(url, viewer | {"X-Session-Id": str(uuid4())}, 401)

    # A browser's video element can't attach either of the normal client headers.
    playback = url + "?playback_session=" + viewer["X-Session-Id"]
    browser = {
        "Cookie": viewer["Cookie"],
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Dest": "video",
        "Origin": ORIGIN,
    }
    get(playback, browser | {"Origin": "https://other.invalid"}, 403)
    get(playback, browser | {"X-Session-Id": viewer["X-Session-Id"]}, 403)
    size = len(full.content)
    for value, start, end in [("2-11", 2, 11), ("-12", size - 12, size - 1), ("5-", 5, size - 1)]:
        part = get(playback, browser, 206, Range="bytes=" + value)
        assert part.headers["content-range"] == f"bytes {start}-{end}/{size}"
        assert part.content == full.content[start : end + 1]
    for value in ["bytes=99-3", "bytes=0-1,2-3", f"bytes={size}-"]:
        bad = get(url, sender, 416, Range=value)
        assert not bad.content and bad.headers["content-range"] == f"bytes */{size}"

    data = b"SimpleChat private document"
    document = publish("file", "текст.txt", "text/plain", data)
    file = get(document + "/attachment", viewer, Range="bytes=0-1")
    assert sha256(file.content).digest() == sha256(data).digest()
    assert file.headers["content-type"] == "application/octet-stream"
    assert "sandbox" in file.headers["content-security-policy"]
    assert file.headers["content-disposition"].startswith("attachment; filename*=UTF-8''%D1")
    api.delete(document, headers=owner).raise_for_status()
    get(document + "/attachment", viewer, 404)

    voice = (
        api.get("chats", headers=sender).raise_for_status().json()["capabilities"]["voice_messages"]
    )
    if voice:
        sound = clip("anullsrc=r=48000:cl=mono", "-c:a", "libopus", "-f", "webm")
        audio = publish("voice", "voice.webm", "audio/webm", sound)
        stream = get(audio + "/attachment", viewer)
        assert stream.headers["content-type"] == "audio/mp4" and stream.content[4:8] == b"ftyp"
        assert stream.headers["content-disposition"] == 'attachment; filename="voice.m4a"'

    for path, target, auth, chat in [
        ("me/avatar", f"profiles/{author}/avatar", sender, None),
        (base + "/avatar", base + "/avatar", owner, group["chat_id"]),
    ]:
        previous = None
        for color in ("teal", "gold"):
            picture = BytesIO()
            Image.new("RGB", (75, 126), color).save(picture, "JPEG")
            asset = upload(api, auth, chat, "avatar", "photo.jpg", "image/jpeg", picture.getvalue())
            api.put(path, headers=auth, json={"asset_id": asset}).raise_for_status()
            image = get(target, viewer)
            assert image.headers["content-type"] == "image/jpeg"
            assert Image.open(BytesIO(image.content)).size == (512, 512)
            assert image.content != previous
            previous = image.content

    api.delete(base + "/members/" + peer, headers=owner).raise_for_status()
    get(playback, browser, 404, Range="bytes=0-1")
    get(base + "/avatar", viewer, 404)
    api.delete(message, headers=owner).raise_for_status()
    get(url, sender, 404, Range="bytes=0-1")
    api.delete("sessions/" + viewer["X-Session-Id"], headers=viewer).raise_for_status()
    get(playback, browser, 401, Range="bytes=0-1")
    print(f"Caddy file delivery passed (iOS, Web, ranges, avatars, ACL, revocation, voice={voice})")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run this check without Python optimization")
    try:
        with httpx.Client(base_url="http://api:8000/v1/", timeout=20, trust_env=False) as api:
            check(api)
    except Exception as error:
        # Never include the request URL, signed parameters, cookies or response bodies.
        line = next(
            frame.lineno
            for frame in reversed(traceback.extract_tb(error.__traceback__))
            if frame.filename == __file__
        )
        raise SystemExit(
            f"File Delivery check failed at line {line} ({type(error).__name__})"
        ) from None
