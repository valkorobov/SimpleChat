#!/bin/sh
# macOS, Xcode and ffmpeg. Exercise the same AudioToolbox decoder as iOS.
set -eu
cd "$(dirname "$0")"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

make_audio() {
  ffmpeg -nostdin -loglevel error -f lavfi -i "sine=frequency=440:sample_rate=24000" \
    -t "$1" -ac "$2" -c:a aac -b:a 48k -movflags +faststart "$tmp/$3.m4a"
}
make_audio 1 1 short
make_audio 300 1 long
make_audio 1 2 stereo
xcrun swiftc -warnings-as-errors -module-cache-path "$tmp/cache" ../ios/VoicePCM.swift main.swift -o "$tmp/check"
"$tmp/check" "$tmp"
