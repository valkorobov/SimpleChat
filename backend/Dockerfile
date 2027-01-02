# Only the integration suite substitutes a local broker for Kafka.
FROM --platform=$BUILDPLATFORM golang:1.27.1-alpine AS media-tests
WORKDIR /src/media-go
COPY --from=readersrc /go.mod /go.sum /src/chat-read-go/
COPY --from=mediasrc /go.mod /go.sum ./
RUN go mod download
COPY --from=mediasrc /internal ./internal
ARG TARGETOS TARGETARCH
RUN --mount=type=cache,target=/root/.cache/go-build \
    mkdir /out && CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH \
    go test -mod=readonly -c -o /out/ ./internal/events ./internal/formats

FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim AS dev
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg poppler-utils util-linux libvips42 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=media-tests /out/events.test /usr/local/bin/media-test
COPY --from=media-tests /out/formats.test /usr/local/bin/media-formats-test
COPY --from=mediaworker /usr/local/bin/media-image /usr/local/bin/media-image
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
