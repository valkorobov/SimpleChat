"""Export the HTTP contract without connecting to a running database."""

import json

from simplechat.bootstrap.settings import Settings
from simplechat.main import create_app


def main() -> None:
    config = Settings("postgresql+asyncpg://localhost/schema", bytes(32))
    print(json.dumps(create_app(config).openapi(), ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
