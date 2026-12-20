"""A test-only, in-memory ES256 authenticator for the WebAuthn JSON transport."""

import base64
import hashlib
import json
import secrets
from typing import Any

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec


def encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


class Authenticator:
    def __init__(self, *, origin: str = "https://chat.test", uv: bool = True, backup: bool = False):
        self.origin = origin
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = secrets.token_bytes(32)
        self.flags = 1 | (4 if uv else 0) | (8 if backup else 0)
        self.counter = 0
        self.handle = ""

    def _data(self, options: dict[str, Any], create: bool) -> tuple[bytes, bytes]:
        op = "create" if create else "get"
        client = json.dumps(
            {
                "type": "webauthn." + op,
                "challenge": options["challenge"],
                "origin": self.origin,
                "crossOrigin": False,
            }
        ).encode()
        rp = options["rp"]["id"] if create else options["rpId"]
        auth = (
            hashlib.sha256(rp.encode()).digest()
            + bytes([self.flags | (64 if create else 0)])
            + self.counter.to_bytes(4, "big")
        )
        return client, auth

    def _proof(self, opts: dict[str, Any], **response: str) -> dict[str, Any]:
        cid = encode(self.credential_id)
        return {
            "challenge_id": opts["challenge_id"],
            "credential": {"type": "public-key", "id": cid, "rawId": cid, "response": response},
        }

    def register(self, opts: dict[str, Any]) -> dict[str, Any]:
        self.handle = opts["options"]["user"]["id"]
        client, auth = self._data(opts["options"], True)
        point = self.key.public_key().public_numbers()
        cose = cbor2.dumps(
            {1: 2, 3: -7, -1: 1, -2: point.x.to_bytes(32, "big"), -3: point.y.to_bytes(32, "big")}
        )
        auth += bytes(16) + len(self.credential_id).to_bytes(2, "big") + self.credential_id + cose
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        return self._proof(
            opts, clientDataJSON=encode(client), attestationObject=encode(attestation)
        )

    def sign(self, opts: dict[str, Any]) -> dict[str, Any]:
        self.counter += 1
        client, auth = self._data(opts["options"], False)
        signature = self.key.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return self._proof(
            opts,
            clientDataJSON=encode(client),
            authenticatorData=encode(auth),
            signature=encode(signature),
            userHandle=self.handle,
        )
