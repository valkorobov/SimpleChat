import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit


def database_url() -> str:
    url = os.environ.get("SIMPLECHAT_DATABASE_URL", "")
    if not url.startswith("postgresql+asyncpg://"):
        raise ValueError("SIMPLECHAT_DATABASE_URL must use postgresql+asyncpg://")
    return url


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str = field(repr=False)
    refresh_key: bytes = field(repr=False)
    web_origin: str = "https://localhost"
    apple_app_id: str = ""

    def __post_init__(self) -> None:
        if len(self.refresh_key) != 32:
            raise ValueError("Set SIMPLECHAT_REFRESH_KEY to 32 random bytes encoded as hex")
        web = urlsplit(self.web_origin)
        if (
            web.scheme != "https"
            or not web.hostname
            or web.username is not None
            or self.web_origin != f"https://{web.netloc}"
        ):
            raise ValueError("SIMPLECHAT_WEB_ORIGIN must be an HTTPS origin without a path")

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=database_url(),
            apple_app_id=os.getenv("SIMPLECHAT_APPLE_APP_ID", ""),
            refresh_key=bytes.fromhex(os.getenv("SIMPLECHAT_REFRESH_KEY", "")),
            web_origin=os.getenv("SIMPLECHAT_WEB_ORIGIN", "https://localhost"),
        )
