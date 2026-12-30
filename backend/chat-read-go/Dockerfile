FROM --platform=$BUILDPLATFORM golang:1.27.1-alpine AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY cmd ./cmd
COPY internal ./internal
COPY probe ./probe
ARG TARGETOS TARGETARCH
RUN --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH go build -mod=readonly -trimpath -ldflags="-s -w" -o /chat-read ./cmd/chat-read

FROM alpine:3.23
COPY --from=build /chat-read /usr/local/bin/chat-read
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/chat-read"]
