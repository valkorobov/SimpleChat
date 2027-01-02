FROM debian:bookworm-slim AS images
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev pkg-config libvips-dev \
    && rm -rf /var/lib/apt/lists/*
COPY media-go/internal/formats/image/convert.c /convert.c
RUN cc -O2 -Wall /convert.c -o /media-image $(pkg-config --cflags --libs vips) -lm

FROM --platform=$BUILDPLATFORM golang:1.27.1-alpine AS build
WORKDIR /src/media-go
COPY chat-read-go/go.mod chat-read-go/go.sum /src/chat-read-go/
COPY media-go/go.mod media-go/go.sum ./
RUN go mod download
COPY chat-read-go/ /src/chat-read-go/
COPY media-go/cmd ./cmd
COPY media-go/internal ./internal
ARG TARGETOS TARGETARCH
RUN --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH go build -mod=readonly -trimpath -ldflags="-s -w" -o /out/media ./cmd/media

FROM debian:bookworm-slim AS runtime
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates ffmpeg util-linux libvips42 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=images /media-image /usr/local/bin/media-image
COPY --from=build /out/media /usr/local/bin/media
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/media"]
