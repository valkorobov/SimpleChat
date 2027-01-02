"""Use locally available runtime layers in a disposable, offline Pi checkout."""

import re
import tempfile
from contextlib import contextmanager


def overlay(worker=None):
    python = """FROM simplechat-backend:b8220bd
COPY src /app/src
COPY arm64/sniffio /app/src/sniffio
ENV PYTHONPATH=/app/src
COPY migrations /app/migrations
COPY session-go/internal/server/grants.sql /app/session-go/internal/server/grants.sql
"""
    images = {
        "migrate": python,
        "calls": python,
        # Keep the real libvips helper and FFmpeg from the offline build.
        "media": "FROM sc-media-offline:arm64\nCOPY arm64/media /usr/local/bin/media",
        "minio": "FROM simplechat-minio:latest",
        "storage-init": "FROM simplechat-storage-init:latest",
    }
    if worker:
        if not re.fullmatch(r"sc-asr-integration-[a-z0-9]{8,24}:worker", worker):
            raise ValueError("Expected an isolated ARM64 worker tag")
        images["transcription"] = f"FROM {worker}"
    services = [
        "chat-read",
        "chat-write",
        "session",
        "realtime",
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
        worker = None
        if getattr(stack, "transcription", False):
            worker = (stack.backend / "arm64/transcription-image").read_text().strip()
            if not worker:
                raise ValueError("Missing worker image")
        file.write(overlay(worker))
        file.flush()
        stack.command += ["-f", file.name]
        try:
            yield
        finally:
            del stack.command[-2:]
