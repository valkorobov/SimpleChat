"""Use locally available runtime layers in a disposable, offline Pi checkout."""

import tempfile
from contextlib import contextmanager


def overlay():
    python = """FROM simplechat-backend:1647648
COPY src /app/src
COPY arm64/sniffio /app/src/sniffio
ENV PYTHONPATH=/app/src
COPY migrations /app/migrations
COPY session-go/internal/server/grants.sql /app/session-go/internal/server/grants.sql
"""
    images = {
        "migrate": python,
        "calls": python,
        "minio": "FROM simplechat-minio:latest",
        "storage-init": "FROM simplechat-storage-init:latest",
    }
    services = [
        "chat-read",
        "chat-write",
        "session",
        "notifications",
        "inbox",
        "profile",
        "presence",
        "file-delivery",
    ]
    for role in services:
        images[role] = f"""FROM simplechat-file-delivery-go:local
COPY arm64/{role} /usr/local/bin/{role}
ENTRYPOINT ["/usr/local/bin/{role}"]
"""
    # Avoid a network fetch even for the Dockerfile frontend. Compose overrides
    # only build instructions. All image names remain scoped to sc-load-*.
    result = "services:\n  kafka-init:\n    environment:\n      JAVA_TOOL_OPTIONS: -XX:TieredStopAtLevel=1\n"
    for role, recipe in images.items():
        result += f"  {role}:\n    build: !override\n      context: .\n      dockerfile_inline: |\n"
        result += "".join("        " + row + "\n" for row in recipe.splitlines())
    return result


@contextmanager
def offline_builds(stack):
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml") as file:
        file.write(overlay())
        file.flush()
        stack.command += ["-f", file.name]
        try:
            yield
        finally:
            del stack.command[-2:]
