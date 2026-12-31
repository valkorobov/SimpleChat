"""Verify encrypted bindings across Go restarts and VAPID key rotation. No live providers."""

import asyncio
import base64
import json
import os
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from failures import recreate_peer, require
from fixture import environment
from notifications_http_check import request
from session_check import guard


def test_key(path=None):
    key = ec.generate_private_key(ec.SECP256R1())
    if path:
        path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        # Only synthetic keys, inside a private TemporaryDirectory. The container runs as UID 10001.
        path.chmod(0o644)
    public = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return base64.urlsafe_b64encode(public).decode().rstrip("=")


def providers(stack, root):
    key_dir = root / "vapid"
    key_dir.mkdir(mode=0o755)
    key_dir.chmod(0o755)
    public = test_key(key_dir / "test.pem")
    test_key(root / "test.p8")
    # Keep provider destinations on container loopback even if a job is queued by mistake.
    block = root / "loopback.yaml"
    block.write_text("""services:
  notifications:
    extra_hosts:
      - "api.sandbox.push.apple.com=127.0.0.1"
      - "fcm.googleapis.com=127.0.0.1"
""")
    stack.env.update(
        SIMPLECHAT_APNS_KEY_SOURCE=str(root / "test.p8"),
        SIMPLECHAT_APNS_ENVIRONMENT="sandbox",
        SIMPLECHAT_APNS_TEAM_ID="TESTTEST00",
        SIMPLECHAT_APNS_KEY_ID="KEYTEST000",
        SIMPLECHAT_APNS_BUNDLE_ID="org.example.app",
        SIMPLECHAT_WEB_PUSH_MODE="on",
        SIMPLECHAT_WEB_PUSH_KEYS_SOURCE=str(key_dir),
        SIMPLECHAT_WEB_PUSH_KEY_ID="test",
        SIMPLECHAT_WEB_PUSH_SUBJECT="mailto:admin@example.org",
        SIMPLECHAT_WEB_PUSH_ENABLED_SINCE="2025-01-01T00:00:00Z",
    )
    for overlay in (
        stack.backend / "apns.compose.yaml",
        stack.backend / "webpush.compose.yaml",
        block,
    ):
        stack.command += ["-f", str(overlay)]
    return public


def subscription():
    return {
        "endpoint": "https://fcm.googleapis.com/" + uuid4().hex,
        "keys": {"auth": secrets.token_urlsafe(16), "p256dh": test_key()},
    }


async def compare(stack, api, data, root):
    await guard(stack)
    web, ios = [dict(h) for h in data[0][201:203]]
    sid, browser = UUID(ios["X-Session-Id"]), UUID(web["X-Session-Id"])
    web.update(
        {
            "X-SimpleChat-Client": "web",
            "Cookie": "__Host-sc-access=" + web.pop("Authorization").removeprefix("Bearer "),
            "Origin": stack.env["SIMPLECHAT_WEB_ORIGIN"],
            "X-CSRF-Protection": "1",
        }
    )
    await stack.databases["identity"].execute(
        "UPDATE sessions SET client='web' WHERE id=$1", browser
    )
    db = stack.databases["notifications"]
    require(not await db.fetchval("SELECT 1 FROM push_jobs"), "Expected empty queue")
    public = providers(stack, root)
    storage = AESGCM(bytes.fromhex(stack.env["SIMPLECHAT_PUSH_KEY"]))
    app, voip, secret = secrets.token_bytes(32), secrets.token_bytes(32), secrets.token_hex(32)
    info = {
        "key_id": "test",
        "events": dict(message=True, membership=True, security=True, incoming_call=False),
        "subscription": subscription(),
    }
    saved = None
    for stage, mode in (("initial", "full"), ("rotation", "hidden"), ("restart", "full")):
        if stage == "rotation":
            # Keep the old VAPID key for users that have not yet resubscribed.
            public = test_key(root / "vapid" / "new.pem")
            stack.env["SIMPLECHAT_WEB_PUSH_KEY_ID"] = "new"
        elif stage == "restart":
            (root / "vapid" / "test.pem").unlink()
        await recreate_peer(stack, "notifications")
        await stack.verify_notifications_image()
        state = await request(api, "GET", "web", web, 200)
        vapid = {"key_id": stack.env["SIMPLECHAT_WEB_PUSH_KEY_ID"], "public_key": public}
        require(state["available"] and state["vapid"] == vapid, "Wrong VAPID key")
        if saved is not None:
            require(state == saved | {"vapid": vapid}, "Inconsistent Web Push status after restart")
        saved = await request(
            api,
            "PUT",
            "web",
            web | {"X-Binding-Revision": state["revision"]},
            200,
            body=info | {"mode": mode},
        )
        if state["binding"]:
            require(
                state["binding"]["binding_id"] == saved["binding"]["binding_id"],
                "Changed Web Push identity on mode update",
            )
        if stage == "rotation":
            # A previous key can maintain an existing binding, but cannot create a new one.
            info["subscription"] = subscription()
            current = web | {"X-Binding-Revision": saved["revision"]}
            await request(
                api, "PUT", "web", current, 409, "vapid_key_changed", info | {"mode": mode}
            )
            info["key_id"] = "new"
            prior = saved["binding"]["binding_id"]
            saved = await request(api, "PUT", "web", current, 200, body=info | {"mode": mode})
            require(
                saved["binding"]["key_id"] == "new" and saved["binding"]["binding_id"] != prior,
                "Web Push resubscription retained stale binding",
            )
        await request(api, "PUT", "device", ios, 204, body={"token": app.hex()})
        await request(
            api, "PUT", "voip-device", ios, 204, body={"device_secret": secret, "token": voip.hex()}
        )
        item, blob = await db.fetchrow(
            "SELECT id,ciphertext FROM push_devices WHERE session_id=$1", browser
        )
        sub = info["subscription"]
        decoded = storage.decrypt(blob[:12], blob[12:], b"web:" + item.bytes)
        require(
            json.loads(decoded) == [sub["endpoint"], sub["keys"]["p256dh"], sub["keys"]["auth"]],
            "Incompatible Web Push ciphertext",
        )
        for table, prefix, token in (("push_devices", b"", app), ("voip_devices", b"voip:", voip)):
            item, blob = await db.fetchrow(
                "SELECT id,ciphertext FROM " + table + " WHERE session_id=$1", sid
            )
            require(
                storage.decrypt(blob[:12], blob[12:], prefix + item.bytes) == token,
                "Incompatible Apple token",
            )
        require(not await db.fetchval("SELECT 1 FROM push_jobs"), "Unexpected delivery")
        print(stage, mode, "Web Push, APNs and PushKit OK", flush=True)


async def check():
    with (
        TemporaryDirectory() as folder,
        patch.dict(
            os.environ,
            LOAD_SESSION="go",
            LOAD_CHAT_READ="both",
            LOAD_SESSION_WORKLOAD="standard",
        ),
    ):
        async with (
            environment(None, inbox_mode="v1") as (_, data, tls, endpoint, stack),
            httpx.AsyncClient(
                base_url="https://" + endpoint, verify=tls, timeout=15, trust_env=False
            ) as api,
        ):
            await compare(stack, api, data, Path(folder))


if __name__ == "__main__":
    asyncio.run(check())
