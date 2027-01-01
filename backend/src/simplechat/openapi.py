"""Export the HTTP contract without connecting to a running database."""

import json
from typing import Any

from fastapi.openapi.utils import get_openapi

from simplechat.bootstrap import chat_write_contract, notifications_contract, presence_contract
from simplechat.bootstrap.settings import ROLES, Settings
from simplechat.main import create_app


def contract() -> dict[str, Any]:
    # Generate component names once across all public routes, including collisions.
    # No lifespan, broker or database is started by the exporter.
    routes = [
        *chat_write_contract.router.routes,
        *notifications_contract.router.routes,
        *presence_contract.router.routes,
    ]
    for role in ROLES:
        config = Settings(
            "postgresql+asyncpg://localhost/schema",
            bytes(32),
            role,
            # Identity and Chat retain direct routes with the same contract as the Go readers.
            legacy_profiles=role == "identity",
            legacy_list=role == "chat",
            legacy_files=role == "chat",
            redis_url="redis://localhost",
        )
        routes.extend(create_app(config).routes)
    return get_openapi(title="SimpleChat", version="0.1.0", routes=routes)


def main() -> None:
    print(json.dumps(contract(), ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
