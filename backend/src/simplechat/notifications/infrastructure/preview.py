"""Seal the optional preview for iOS. The original APNs alert stays neutral."""

import base64
import json
from dataclasses import replace
from uuid import UUID

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, EllipticCurvePublicKey
from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite

from simplechat.notifications.application.content import (
    Content,
    MessageContent,
    display_fields,
    truncate_preview,
)

_SUITE = Suite(KEM.P256, KDF.HKDF_SHA256, AEAD.AES_256_GCM)
_APNS_LIMIT = 4096


def _json(value: object) -> bytes:
    # Match the compact UTF-8 JSON sent by the HTTP/2 transport.
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def _info(account_id: UUID, payload: dict[str, object]) -> bytes:
    # The extension reconstructs the recipient ID from its active account.
    kind = payload["kind"]
    target = (
        payload["event_id"]
        if kind == "security"
        else f"{payload['chat_id']}|{payload['membership_id']}"
    )
    return f"simplechat.push.v1|{account_id}|{kind}|{target}".encode("ascii")


def with_preview(
    payload: dict[str, object],
    content: Content | None,
    key: bytes | None,
    account_id: UUID,
) -> dict[str, object]:
    aps = payload.get("aps")
    if content is None or not key or len(key) != 65 or not isinstance(aps, dict):
        return payload
    try:
        public = EllipticCurvePublicKey.from_encoded_point(SECP256R1(), key)
        info = _info(account_id, payload)
        while True:
            fields = display_fields(content)
            encrypted = _SUITE.encrypt(_json(fields), public, info=info)
            result = {
                **payload,
                "aps": {**aps, "mutable-content": 1},
                "preview": {
                    "version": 1,
                    "ciphertext": base64.b64encode(encrypted).decode("ascii"),
                },
            }
            if len(_json(result)) <= _APNS_LIMIT:
                return result
            if not isinstance(content, MessageContent) or len(content.text) <= 64:
                return payload
            content = replace(content, text=truncate_preview(content.text, 64))
    except (ValueError, UnsupportedAlgorithm):
        return payload
