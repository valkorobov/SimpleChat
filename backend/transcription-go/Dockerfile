FROM golang:1.27.1-bookworm@sha256:8d48e12ec56735e9358640898b9d9b9fcca110612ed8a5567438c0a1baa24e66 AS tools

FROM tools AS sources
WORKDIR /src
RUN curl -fsSL --retry 3 https://codeload.github.com/alesha-pro/tinyasr-server/tar.gz/2e45ef69587fa4644ea64aba48ce5c7b118be7d7 -o server.tar.gz \
 && echo 'fff053be98cd4631bd0f1495646f0e4675ea041b74669e752050343605da7413  server.tar.gz' | sha256sum -c - \
 && tar -xzf server.tar.gz --strip-components=1
WORKDIR /models
RUN curl -fsSL --retry 3 https://huggingface.co/alesha-pro/TinyASR-RU-IT/resolve/f485418f3326d2b9c07fa233f4f529b9678b3b40/en-ru-uk.tzf.gz -o en-ru-uk.tzf.gz \
 && echo '958637b6342deec87e18c991a19368440772367447c94f438f2d05c27f0515cf  en-ru-uk.tzf.gz' | sha256sum -c - \
 && curl -fsSL --retry 3 https://huggingface.co/TelegramMessenger/TinyASR/resolve/688bb321efd4609a4ff1378647faba0a6ce4e48e/models/silero_vad.onnx.gz -o silero_vad.onnx.gz \
 && echo '4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13  silero_vad.onnx.gz' | sha256sum -c -

FROM rust:1.93-slim-bookworm@sha256:5b9332190bb3b9ece73b810cd1f1e9f06343b294ce184bcb067f0747d7d333ea AS asr
WORKDIR /src
COPY --from=sources /src ./
# Never tune for the build machine. Pi 4 needs the generic gzip loader.
RUN RUSTFLAGS='-C target-cpu=generic' cargo build -j 2 --locked --release --bin tinyasr-server

FROM tools AS decoder
WORKDIR /decoder
# Only a local, normalized AAC/M4A input and a PCM output. No network protocols.
RUN curl -fsSL --retry 3 https://ffmpeg.org/releases/ffmpeg-8.0.1.tar.gz -o ffmpeg.tar.gz \
 && echo 'ed1cfade43aab7711c88937a0afc15b7b22efdc528c6ff074b4027c55a3c175c  ffmpeg.tar.gz' | sha256sum -c - \
 && tar -xzf ffmpeg.tar.gz --strip-components=1
RUN ./configure --disable-autodetect --disable-network --disable-everything \
    --disable-doc --disable-debug --disable-x86asm --disable-ffprobe --disable-ffplay \
    --enable-demuxer=mov --enable-decoder=aac --enable-protocol=file \
    --enable-muxer=wav --enable-encoder=pcm_s16le --enable-filter=aresample \
 && make -j 2 ffmpeg >/dev/null

FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c AS runtime
COPY --from=decoder /decoder/ffmpeg /usr/local/bin/ffmpeg
COPY --from=asr /src/target/release/tinyasr-server /usr/local/bin/tinyasr-server
COPY --from=asr /src/LICENSE /usr/share/doc/transcription/LICENSE
COPY --from=asr /src/NOTICE /usr/share/doc/transcription/tinyasr-server.NOTICE
COPY --from=decoder /decoder/COPYING.LGPLv2.1 /decoder/ffmpeg.tar.gz /usr/share/doc/transcription/
COPY --from=sources /models/ /models/
COPY NOTICE Silero.LICENSE /usr/share/doc/transcription/
USER 10001:10001

FROM tools AS build
WORKDIR /src
COPY go.mod ./
COPY cmd ./cmd
RUN --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 go build -mod=readonly -trimpath -ldflags="-s -w" -o /transcription ./cmd/transcription

FROM runtime
COPY --from=build /transcription /usr/local/bin/transcription
ENTRYPOINT ["/usr/local/bin/transcription"]
