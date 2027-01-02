FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim AS dev
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg poppler-utils util-linux \
    && rm -rf /var/lib/apt/lists/*
COPY --from=writer /usr/local/bin/chat-write /usr/local/bin/chat-write
COPY --from=notifier /usr/local/bin/notifications /usr/local/bin/notifications
COPY --from=directory /usr/local/bin/profile /usr/local/bin/profile
COPY --from=inbox /usr/local/bin/inbox /usr/local/bin/inbox
COPY --from=presence /usr/local/bin/presence /usr/local/bin/presence
COPY --from=realtime /usr/local/bin/realtime /usr/local/bin/realtime
COPY --from=session /usr/local/bin/session /usr/local/bin/session

FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim AS build
WORKDIR /app
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable --compile-bytecode

FROM python:3.13-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends curl ffmpeg poppler-utils util-linux \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=build /app/.venv .venv
COPY alembic.ini ./
COPY migrations ./migrations
COPY session-go/internal/server/grants.sql ./session-go/internal/server/grants.sql
USER 10001:10001
CMD ["uvicorn", "simplechat.main:create_service", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
