"""Browser registration data. A provider URL is a sensitive, untrusted capability."""

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit
from uuid import UUID


@dataclass(frozen=True, slots=True)
class WebEvents:
    message: bool
    membership: bool
    security: bool
    incoming_call: bool


DEFAULT_EVENTS = WebEvents(message=True, membership=True, security=True, incoming_call=False)


@dataclass(frozen=True, slots=True)
class WebPolicy:
    key_id: str = ""
    public_key: str = ""
    enabled_since: datetime | None = None
    accounts: frozenset[UUID] | None = None

    def allows(self, account_id: UUID, created_at: datetime | None = None) -> bool:
        return (
            self.enabled_since is not None
            and (self.accounts is None or account_id in self.accounts)
            and (created_at is None or created_at >= self.enabled_since)
        )


def _decode_key(value: str, size: int) -> bytes:
    if not isinstance(value, str) or len(value) != (size * 8 + 5) // 6:
        raise ValueError("Invalid subscription key length")
    decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if base64.urlsafe_b64encode(decoded).rstrip(b"=").decode() != value:
        raise ValueError("Invalid subscription key")
    return decoded


# Do not generalize this list to arbitrary Google, Microsoft or Apple services.
_PROVIDERS = re.compile(
    r"fcm\.googleapis\.com|updates\.push\.services\.mozilla\.com|"
    r"(?:[a-z0-9-]+\.)?web\.push\.apple\.com|"
    r"(?:[a-z0-9-]+\.){1,3}notify\.windows\.com"
)


@dataclass(frozen=True, slots=True, repr=False)
class WebSubscription:
    endpoint: str
    p256dh: str
    auth: str

    def keys(self) -> tuple[bytes, bytes]:
        point = _decode_key(self.p256dh, 65)
        if point[0] != 4:
            raise ValueError("Invalid subscription key format")
        return point, _decode_key(self.auth, 16)

    def validate(self) -> None:
        if not isinstance(self.endpoint, str) or not re.fullmatch(
            r"https://[!-~]{1,2040}", self.endpoint
        ):
            raise ValueError("Invalid push address")
        url = urlsplit(self.endpoint)
        if (
            not _PROVIDERS.fullmatch(url.netloc)
            or not url.path.startswith("/")
            or len(url.path) < 2
            or "\\" in self.endpoint
            or "#" in self.endpoint
        ):
            raise ValueError("Invalid push provider")
        self.keys()

    def digest(self) -> bytes:
        return hashlib.sha256(b"web:" + self.endpoint.encode("ascii")).digest()

    def encode(self) -> bytes:
        return json.dumps([self.endpoint, self.p256dh, self.auth], separators=(",", ":")).encode()

    @classmethod
    def decode(cls, data: bytes) -> "WebSubscription":
        fields = json.loads(data)
        if not isinstance(fields, list) or len(fields) != 3:
            raise ValueError("Invalid subscription")
        result = cls(*fields)
        result.validate()
        return result
