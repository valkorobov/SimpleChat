FROM --platform=$BUILDPLATFORM golang:1.27.1-alpine AS build
WORKDIR /src/session-go
COPY chat-read-go/go.mod chat-read-go/go.sum /src/chat-read-go/
COPY session-go/go.mod session-go/go.sum ./
RUN go mod download
COPY chat-read-go/ /src/chat-read-go/
COPY session-go/cmd ./cmd
COPY session-go/internal ./internal
ARG TARGETOS TARGETARCH
RUN --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH go build -mod=readonly -trimpath -ldflags="-s -w" -o /session ./cmd/session

FROM alpine:3.23
COPY --from=build /session /usr/local/bin/session
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/session"]
