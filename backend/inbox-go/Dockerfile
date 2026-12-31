FROM --platform=$BUILDPLATFORM golang:1.27.1-alpine AS build
WORKDIR /src/inbox-go
COPY chat-read-go/go.mod chat-read-go/go.sum /src/chat-read-go/
COPY inbox-go/go.mod inbox-go/go.sum ./
RUN go mod download
COPY chat-read-go/ /src/chat-read-go/
COPY inbox-go/cmd ./cmd
COPY inbox-go/internal ./internal
ARG TARGETOS TARGETARCH
RUN --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH go build -mod=readonly -trimpath -ldflags="-s -w" -o /inbox ./cmd/inbox

FROM alpine:3.23
COPY --from=build /inbox /usr/local/bin/inbox
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/inbox"]
