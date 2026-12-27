#!/bin/sh
# Requires the iOS pods and a booted simulator. No installation, Apple
# credentials, remote signaling backend, permission changes or live audio.
set -eu
cd "$(dirname "$0")/.."
sdk="$(xcrun --show-sdk-path --sdk iphonesimulator)"
webrtc="$PWD/ios/Pods/JitsiWebRTC/WebRTC.xcframework/ios-arm64_x86_64-simulator"
binary="$(mktemp -d)/VoicePeerTests"
xcrun --sdk iphonesimulator swiftc -sdk "$sdk" -target "$(uname -m)-apple-ios16.4-simulator" \
  -F "$webrtc" -Xlinker -rpath -Xlinker "$webrtc" \
  modules/simplechat-calls/ios/CallBinding.swift modules/simplechat-calls/ios/CallPeer.swift \
  modules/simplechat-calls/ios/CallTransport.swift tests/VoicePeerTests.swift -o "$binary"
xcrun simctl spawn "${SIMPLECHAT_SIMULATOR:-booted}" "$binary"
