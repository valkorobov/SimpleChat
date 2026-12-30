import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit


def database_url() -> str:
    url = os.environ.get("SIMPLECHAT_DATABASE_URL", "")
    if not url.startswith("postgresql+asyncpg://"):
        raise ValueError("SIMPLECHAT_DATABASE_URL must use postgresql+asyncpg://")
    return url


# Python application roles only. Session, Chat Read, Chat Write and File Delivery use Go.
DATABASES = {
    "identity": "identity",
    "chat": "chat",
    "realtime": None,
    "calls": None,
    "notifications": "notifications",
    "media": "media",
    "presence": "realtime",  # Retain the original visit table, migration history and grants.
    "profile": "profile",
    "inbox": "inbox",
}
ROLES = tuple(DATABASES)


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str = field(repr=False)
    refresh_key: bytes = field(repr=False)
    service: str
    legacy_profiles: bool = False
    legacy_list: bool = False
    legacy_files: bool = False
    web_origin: str = "https://localhost"
    apple_app_id: str = ""
    failed_logins: int = 5
    unusual_activity: int = 3
    social_limit: int = 3
    redis_url: str = field(default="", repr=False)
    push_key: bytes = field(default=b"", repr=False)
    chat_pool_size: int = 7
    identity_pool_size: int = 15

    def __post_init__(self) -> None:
        if self.service not in ROLES:
            raise ValueError("Invalid SIMPLECHAT_SERVICE")
        if self.service == "chat" and self.chat_pool_size < 2:
            raise ValueError("SIMPLECHAT_CHAT_POOL_SIZE must leave room for SQL requests")
        if self.service == "identity" and not 1 <= self.identity_pool_size <= 15:
            raise ValueError("SIMPLECHAT_IDENTITY_POOL_SIZE must be between 1 and 15")
        if self.service == "identity" and len(self.refresh_key) != 32:
            raise ValueError("Set SIMPLECHAT_REFRESH_KEY to 32 random bytes encoded as hex")
        if self.service == "notifications" and len(self.push_key) != 32:
            raise ValueError("Set SIMPLECHAT_PUSH_KEY to 32 bytes encoded as hex")
        if not all(
            1 <= n <= 1000 for n in (self.failed_logins, self.unusual_activity, self.social_limit)
        ):
            raise ValueError("Invalid security threshold")
        web = urlsplit(self.web_origin)
        if (
            web.scheme != "https"
            or not web.hostname
            or web.username is not None
            or self.web_origin != f"https://{web.netloc}"
        ):
            raise ValueError("SIMPLECHAT_WEB_ORIGIN must be an HTTPS origin without a path")

    @classmethod
    def from_env(cls, service: str) -> "Settings":
        return cls(
            database_url=database_url() if DATABASES.get(service) else "",
            service=service,
            chat_pool_size=int(os.getenv("SIMPLECHAT_CHAT_POOL_SIZE", "7"))
            if service == "chat"
            else 15,
            identity_pool_size=int(os.getenv("SIMPLECHAT_IDENTITY_POOL_SIZE", "15"))
            if service == "identity"
            else 15,
            legacy_profiles=os.getenv("SIMPLECHAT_PROFILE_OWNER") == "identity",
            legacy_list=os.getenv("SIMPLECHAT_INBOX_OWNER") == "chat",
            legacy_files=os.getenv("SIMPLECHAT_FILES_OWNER") == "chat",
            redis_url=os.environ["SIMPLECHAT_REDIS_URL"]
            if service in {"realtime", "presence", "calls"}
            else "",
            push_key=bytes.fromhex(os.getenv("SIMPLECHAT_PUSH_KEY", ""))
            if service == "notifications"
            else b"",
            failed_logins=int(os.getenv("SIMPLECHAT_FAILED_LOGINS", "5")),
            unusual_activity=int(os.getenv("SIMPLECHAT_ACTIVITY_LIMIT", "3")),
            social_limit=int(os.getenv("SIMPLECHAT_SOCIAL_LIMIT", "3")),
            apple_app_id=os.getenv("SIMPLECHAT_APPLE_APP_ID", ""),
            refresh_key=bytes.fromhex(os.getenv("SIMPLECHAT_REFRESH_KEY", ""))
            if service == "identity"
            else b"",
            web_origin=os.getenv("SIMPLECHAT_WEB_ORIGIN", "https://localhost"),
        )
