#!/bin/sh
# Requires the iOS pods and a booted simulator. No installation, Apple
# credentials, remote signaling backend, permission changes or live audio.
# Pass --web to also test against Chromium, --traffic to compare RTP byte
# counters for the same synthetic 720p input with savings disabled/enabled.
set -eu
cd "$(dirname "$0")/.."
sdk="$(xcrun --show-sdk-path --sdk iphonesimulator)"
webrtc="$PWD/ios/Pods/JitsiWebRTC/WebRTC.xcframework/ios-arm64_x86_64-simulator"
binary="$(mktemp -d)/VoicePeerTests"
xcrun --sdk iphonesimulator swiftc -sdk "$sdk" -target "$(uname -m)-apple-ios16.4-simulator" \
  -F "$webrtc" -Xlinker -rpath -Xlinker "$webrtc" \
  modules/simplechat-calls/ios/CallBinding.swift modules/simplechat-calls/ios/CallPeer.swift \
  modules/simplechat-calls/ios/CallStatistics.swift modules/simplechat-calls/ios/CallMediaState.swift \
  modules/simplechat-calls/ios/CallBlur.swift modules/simplechat-calls/ios/ScreenShare.swift \
  modules/simplechat-calls/ios/CallPiP.swift tests/CallFrameTests.swift \
  modules/simplechat-calls/ios/CallCamera.swift modules/simplechat-calls/ios/CallVideo.swift \
  modules/simplechat-calls/ios/VideoQuality.swift \
  modules/simplechat-calls/ios/CallTransport.swift tests/VoicePeerTests.swift -o "$binary"
xcrun simctl spawn "${SIMPLECHAT_SIMULATOR:-booted}" "$binary" "$PWD/../contracts/call-media-v2.json" "$@"
for option in "$@"; do
  if [ "$option" = --web ]; then node tests/video-interop.mjs "$binary"; fi
done
