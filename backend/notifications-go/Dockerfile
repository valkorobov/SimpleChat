FROM --platform=$BUILDPLATFORM golang:1.27.1-alpine AS build
WORKDIR /src/notifications-go
COPY chat-read-go/go.mod chat-read-go/go.sum /src/chat-read-go/
COPY notifications-go/go.mod notifications-go/go.sum ./
RUN go mod download
COPY chat-read-go/ /src/chat-read-go/
COPY notifications-go/cmd ./cmd
COPY notifications-go/internal ./internal
ARG TARGETOS TARGETARCH
RUN --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH go build -mod=readonly -trimpath -ldflags="-s -w" -o /notifications ./cmd/notifications

FROM alpine:3.23
COPY --from=build /notifications /usr/local/bin/notifications
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/notifications"]
