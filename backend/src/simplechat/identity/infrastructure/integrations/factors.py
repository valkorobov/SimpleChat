"""WebAuthn and TOTP adapters. No caller-supplied origins or verification policy."""

import json
import secrets
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import pyotp
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    CredentialDeviceType,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from simplechat.identity.domain.factors import Key
from simplechat.shared.errors import AppError


def handle(account_id: UUID, trusted: bool) -> bytes:
    return (b"device-" if trusted else b"") + account_id.bytes


class FactorCrypto:
    def __init__(self, master: bytes, origin: str) -> None:
        self.cipher = AESGCM(
            HKDF(
                algorithm=hashes.SHA256(), length=32, salt=None, info=b"simplechat-totp-v1"
            ).derive(master)
        )
        self.origin = origin
        self.rp_id = urlsplit(origin).hostname or ""

    def new_totp(self, account_id: UUID) -> tuple[str, bytes]:
        raw = pyotp.random_base32()
        iv = secrets.token_bytes(12)
        return raw, iv + self.cipher.encrypt(iv, raw.encode(), account_id.bytes)

    def step(self, account_id: UUID, secret: bytes, code: str, now: datetime) -> int:
        if len(code) == 6 and code.isascii() and code.isdigit():
            raw = self.cipher.decrypt(secret[:12], secret[12:], account_id.bytes)
            totp = pyotp.TOTP(raw.decode())
            current = int(now.timestamp()) // totp.interval
            for index in (current, current - 1, current + 1):
                if secrets.compare_digest(totp.at(index * totp.interval), code):
                    return index
        raise AppError("invalid_totp", 403)

    def nonce(self) -> bytes:
        return secrets.token_bytes(32)

    def options(
        self, nonce: bytes, registration: UUID | None, trusted: bool, keys: list[Key]
    ) -> dict[str, Any]:
        descriptors = [PublicKeyCredentialDescriptor(id=k.credential_id) for k in keys]
        uv = UserVerificationRequirement.REQUIRED
        if registration:
            label = ("Device " if trusted else "SimpleChat ") + registration.hex[:10]
            opts = generate_registration_options(
                rp_id=self.rp_id,
                rp_name="SimpleChat",
                challenge=nonce,
                user_id=handle(registration, trusted),
                user_name=label,
                exclude_credentials=descriptors,
                authenticator_selection=AuthenticatorSelectionCriteria(
                    resident_key=ResidentKeyRequirement.REQUIRED,
                    require_resident_key=True,
                    user_verification=uv,
                ),
            )
            return dict(json.loads(options_to_json(opts)))
        auth = generate_authentication_options(
            rp_id=self.rp_id, challenge=nonce, user_verification=uv, allow_credentials=descriptors
        )
        return dict(json.loads(options_to_json(auth)))

    def register(
        self, nonce: bytes, data: dict[str, Any], trusted: bool
    ) -> tuple[bytes, bytes, int]:
        try:
            result = verify_registration_response(
                credential=data,
                expected_challenge=nonce,
                expected_rp_id=self.rp_id,
                expected_origin=self.origin,
                require_user_verification=True,
            )
        except Exception:
            raise AppError("invalid_passkey", 403) from None
        if trusted and result.credential_device_type != CredentialDeviceType.SINGLE_DEVICE:
            raise AppError("device_bound_required", 409)
        return result.credential_id, result.credential_public_key, result.sign_count

    def identifier(self, data: dict[str, Any]) -> bytes:
        try:
            return base64url_to_bytes(data["rawId"])
        except Exception:
            raise AppError("invalid_passkey", 403) from None

    def verify(self, nonce: bytes, data: dict[str, Any], key: Key) -> int:
        try:
            user = data["response"].get("userHandle")
            if user and base64url_to_bytes(user) != handle(key.account_id, key.trusted):
                raise ValueError
            result = verify_authentication_response(
                credential=data,
                expected_challenge=nonce,
                expected_rp_id=self.rp_id,
                expected_origin=self.origin,
                credential_public_key=key.public_key,
                credential_current_sign_count=key.counter,
                require_user_verification=True,
            )
            if result.credential_id != key.credential_id or (
                key.trusted and result.credential_device_type != CredentialDeviceType.SINGLE_DEVICE
            ):
                raise ValueError
            return result.new_sign_count
        except Exception:
            raise AppError("invalid_passkey", 403) from None
