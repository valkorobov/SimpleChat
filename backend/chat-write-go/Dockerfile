FROM --platform=$BUILDPLATFORM golang:1.27.1-alpine AS build
WORKDIR /src/chat-write-go
COPY chat-read-go/go.mod chat-read-go/go.sum /src/chat-read-go/
COPY chat-write-go/go.mod chat-write-go/go.sum ./
RUN go mod download
COPY chat-read-go/ /src/chat-read-go/
COPY chat-write-go/cmd ./cmd
COPY chat-write-go/internal ./internal
ARG TARGETOS TARGETARCH
RUN --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH go build -mod=readonly -trimpath -ldflags="-s -w" -o /chat-write ./cmd/chat-write

FROM alpine:3.23
COPY --from=build /chat-write /usr/local/bin/chat-write
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/chat-write"]
