#!/usr/bin/env bash
# Explicit opt-in. The app can use server transcription without these artifacts.
set -euo pipefail
export LC_ALL=C RUSTUP_AUTO_INSTALL=0
cd "$(dirname "$0")/.."

case "$*" in
    web) runtime=public/asr; targets=(wasm32-unknown-unknown) ;;
    ios) runtime=modules/tinyasr/ios/runtime; targets=(aarch64-apple-ios aarch64-apple-ios-sim x86_64-apple-ios) ;;
    *) echo "Usage: bash asr/build.sh web|ios" >&2; exit 2 ;;
esac
if command -v sha256sum >/dev/null; then
    sha=(sha256sum)
else
    sha=(shasum -a 256)
fi

# Check inputs AND actual output bytes before requiring a compiler or network.
# Relative paths make the cache independent of the checkout and staging paths.
hash_tree() {
    find "$1" -type f ! -name .build-id | sort | while IFS= read -r file; do
        "${sha[@]}" "$file"
    done
}
inputs=$(
    {
        echo "$1"
        "${sha[@]}" ../backend/transcription-go/Silero.LICENSE
        hash_tree asr
    } | "${sha[@]}"
)
fingerprint() {
    {
        echo "$inputs"
        (cd "$1" && hash_tree .)
    } | "${sha[@]}" | cut -d ' ' -f1
}
if [[ -f "$runtime/.build-id" && "$(< "$runtime/.build-id")" == "$(fingerprint "$runtime")" ]]; then
    echo "TinyASR $1 is up to date"
    exit 0
fi

has_toolchain() {
    command -v cargo >/dev/null && [[ $(rustc --version 2>/dev/null) == "rustc 1.93."* ]] || return 1
    local target
    for target in "${targets[@]}"; do
        [[ -d $(rustc --target "$target" --print target-libdir) ]] || return 1
    done
}
docker_build=false
if ! has_toolchain; then
    if [[ $1 == web ]] && command -v docker >/dev/null; then
        docker_build=true
    else
        echo "TinyASR $1 requires Rust 1.93.x with targets: ${targets[*]} (or Docker for web)" >&2
        exit 1
    fi
fi

tmp=$(mktemp -d "${TMPDIR:-/tmp}/simplechat-asr.XXXXXXXX")
tmp=$(cd "$tmp" && pwd -P)
cleanup() {
    if [[ -d "$tmp/previous" && ! -e "$runtime" ]]; then
        mv "$tmp/previous" "$runtime"
    fi
    rm -rf "$tmp"
}
trap cleanup EXIT
out="$tmp/runtime"
mkdir "$tmp/server" "$out"

# Keep revisions, SHA-256 digests and the Rust image aligned with backend/transcription-go/Dockerfile.
fetch() {
    local name=$1 digest=$2 url=$3
    curl -fsSL --retry 3 "$url" -o "$tmp/$name"
    echo "$digest  $name" | (cd "$tmp" && "${sha[@]}" -c -)
}
fetch server.tar.gz fff053be98cd4631bd0f1495646f0e4675ea041b74669e752050343605da7413 \
    https://codeload.github.com/alesha-pro/tinyasr-server/tar.gz/2e45ef69587fa4644ea64aba48ce5c7b118be7d7
fetch model.tzf.gz 958637b6342deec87e18c991a19368440772367447c94f438f2d05c27f0515cf \
    https://huggingface.co/alesha-pro/TinyASR-RU-IT/resolve/f485418f3326d2b9c07fa233f4f529b9678b3b40/en-ru-uk.tzf.gz
fetch vad.onnx.gz 4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13 \
    https://huggingface.co/TelegramMessenger/TinyASR/resolve/688bb321efd4609a4ff1378647faba0a6ce4e48e/models/silero_vad.onnx.gz

tar -xzf "$tmp/server.tar.gz" -C "$tmp/server" --strip-components=1
cp -R asr "$tmp/build"
# Only the standalone engine, without the server workspace or its native CPU flags.
cp -R "$tmp/server/crates/tinyasr" "$tmp/build/tinyasr"
cp asr/NOTICE ../backend/transcription-go/Silero.LICENSE "$tmp/build/tinyasr/LICENSE" "$out/"
cp "$tmp/server/NOTICE" "$out/tinyasr-server.NOTICE"

(
    cd "$tmp/build"
    unset RUSTFLAGS CARGO_ENCODED_RUSTFLAGS CARGO_TARGET_DIR
    if [[ $1 == web ]]; then
        export RUSTFLAGS='-C target-feature=+simd128 -C link-arg=--max-memory=268435456'
        args=(cargo rustc --release --locked --offline --target wasm32-unknown-unknown --crate-type cdylib)
        if $docker_build; then
            # Read-only source mount. Stream only the binary back, even on rootful Docker.
            docker run --rm -v "$PWD:/build:ro" -w /build -e RUSTFLAGS -e CARGO_TARGET_DIR=/tmp/target \
                rust:1.93-slim-bookworm@sha256:5b9332190bb3b9ece73b810cd1f1e9f06343b294ce184bcb067f0747d7d333ea \
                sh -ec 'rustup target add wasm32-unknown-unknown >&2
                        "$@" >&2
                        cat /tmp/target/wasm32-unknown-unknown/release/simplechat_asr.wasm' \
                sh "${args[@]}" > "$out/engine.wasm"
        else
            "${args[@]}"
            cp target/wasm32-unknown-unknown/release/simplechat_asr.wasm "$out/engine.wasm"
        fi
        cp "$tmp/model.tzf.gz" "$tmp/vad.onnx.gz" "$out/"
    else
        export IPHONEOS_DEPLOYMENT_TARGET=16.4
        for target in "${targets[@]}"; do
            cargo rustc --release --locked --offline --target "$target" --crate-type staticlib
        done
        lipo -create target/{aarch64-apple-ios-sim,x86_64-apple-ios}/release/libsimplechat_asr.a \
            -output libsimplechat_asr.a
        xcodebuild -create-xcframework \
            -library target/aarch64-apple-ios/release/libsimplechat_asr.a -headers include \
            -library libsimplechat_asr.a -headers include -output "$out/SimpleChatASR.xcframework"
        gzip -dc "$tmp/model.tzf.gz" > "$out/model.tzf"
        gzip -dc "$tmp/vad.onnx.gz" > "$out/vad.onnx"
    fi
)

fingerprint "$out" > "$out/.build-id"
mkdir -p "$(dirname "$runtime")"
if [[ -d "$runtime" ]]; then mv "$runtime" "$tmp/previous"; fi
mv "$out" "$runtime"
echo "Built TinyASR $1 in $runtime"
