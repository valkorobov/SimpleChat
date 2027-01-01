FROM --platform=$BUILDPLATFORM golang:1.27.1-alpine AS build
WORKDIR /src/presence-go
COPY chat-read-go/go.mod chat-read-go/go.sum /src/chat-read-go/
COPY presence-go/go.mod presence-go/go.sum ./
RUN go mod download
COPY chat-read-go/ /src/chat-read-go/
COPY presence-go/cmd ./cmd
COPY presence-go/internal ./internal
ARG TARGETOS TARGETARCH
RUN --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH go build -mod=readonly -trimpath -ldflags="-s -w" -o /presence ./cmd/presence

FROM alpine:3.23
COPY --from=build /presence /usr/local/bin/presence
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/presence"]
