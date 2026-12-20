import hashlib
import secrets
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class TokenSecrets:
    def __init__(self, key: bytes) -> None:
        self.cipher = AESGCM(key)

    def generate(self) -> str:
        return secrets.token_urlsafe(32)

    def digest(self, value: str) -> bytes:
        return hashlib.sha256(value.encode()).digest()

    def seal(self, session_id: UUID, request_id: UUID, access: str, refresh: str) -> bytes:
        nonce = secrets.token_bytes(12)
        return nonce + self.cipher.encrypt(
            nonce, f"{access}.{refresh}".encode(), session_id.bytes + request_id.bytes
        )

    def unseal(self, session_id: UUID, request_id: UUID, ciphertext: bytes) -> tuple[str, str]:
        value = self.cipher.decrypt(
            ciphertext[:12], ciphertext[12:], session_id.bytes + request_id.bytes
        )
        access, refresh = value.decode().split(".")
        return access, refresh
