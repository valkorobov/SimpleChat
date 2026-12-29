// Run with tests/check-voice-peer.sh on a booted iOS simulator. Calls use
// local candidates only. Neither WebRTC participant activates the microphone.
import Foundation
import WebRTC

private final class FakeCamera: VideoInput {
  let front: Bool
  let source: RTCVideoSource
  init(screen: Bool = false) {
    front = !screen
    source = CallPeer.factory.videoSource(forScreenCast: screen)
  }
  lazy var track = CallPeer.factory.videoTrack(with: source, trackId: UUID().wire)
  private lazy var capturer = RTCVideoCapturer(delegate: source)
  private var shade: UInt8 = 0
  private(set) var stopped = false

  func frame() {
    guard !stopped else { return }
    let buffer = RTCMutableI420Buffer(width: front ? 320 : 384, height: front ? 240 : 216)
    shade &+= 9
    memset(buffer.mutableDataY, Int32(shade), Int(buffer.strideY * buffer.height))
    memset(buffer.mutableDataU, 128, Int(buffer.strideU * buffer.chromaHeight))
    memset(buffer.mutableDataV, 128, Int(buffer.strideV * buffer.chromaHeight))
    send(buffer)
  }

  func send(_ buffer: RTCMutableI420Buffer) {
    let frame = RTCVideoFrame(buffer: buffer, rotation: ._0, timeStampNs: Int64(DispatchTime.now().uptimeNanoseconds))
    source.capturer(capturer, didCapture: frame)
  }

  func stop() { stopped = true }
}

private final class ScreenView: NSObject, RTCVideoRenderer {
  var size = CGSize.zero
  var timestamp: Int64?
  func setSize(_ size: CGSize) { self.size = size }
  func renderFrame(_ frame: RTCVideoFrame?) { timestamp = frame?.timeStampNs }
}

private final class Inbox {
  var messages = [[String: Any]]()
  var connected = false
  var routes = [Int: String]()
  var frames = Set<Int>()
  var offers = 0

  func offer(_ message: [String: Any]) {
    if message["type"] as? String == "offer" { offers += 1 }
    if message["type"] as? String == "video_frame" {
      precondition(frames.insert(message["generation"] as! Int).inserted)
    } else if message["type"] as? String == "connected" {
      routes[message["generation"] as! Int] = message["route"] as? String
    } else {
      messages.append(message)
    }
  }

  func state(_ state: RTCPeerConnectionState) {
    connected = state == .connected
  }

  @MainActor
  func drain(into peer: CallPeer, ticket: CallTicket) async throws {
    while !messages.isEmpty { try await peer.receive(messages.removeFirst(), ticket: ticket) }
  }
}

@main
struct VoicePeerTests {
  // The optional interop harness supplies only a loopback signaling channel.
  // WebRTC sends the synthetic frames and receives Chromium's test audio.
  @MainActor
  private static func browser(_ url: URL, caller: Bool) async throws {
    precondition(url.host == "127.0.0.1" && url.scheme == "ws")
    let socket = URLSession.shared.webSocketTask(with: url)
    socket.resume()
    func send(_ frame: [String: Any]) {
      let data = try! JSONSerialization.data(withJSONObject: frame)
      socket.send(.string(String(decoding: data, as: UTF8.self))) { _ in }
    }
    let ticket = CallTicket(ticket: "ios", ice_servers: [], relay_only: false, video_enabled: true)
    let video = CallVideo {}
    let peer = CallPeer(caller: caller, video: video, output: send, state: { _ in })
    peer.mute(true)
    let timer = Task { @MainActor in
      for i in 1...1500 {
        try await Task.sleep(for: .milliseconds(40))
        (video.input as? FakeCamera)?.frame()
        if i % 25 == 0 { peer.tick() }
      }
      socket.cancel()
    }
    defer {
      timer.cancel()
      peer.close()
      socket.cancel(with: .normalClosure, reason: nil)
    }
    send(["ticket": ticket.ticket])
    while case .string(let text) = try await socket.receive() {
      let frame = try JSONSerialization.jsonObject(with: Data(text.utf8)) as! [String: Any]
      switch frame["type"] as? String {
      case "test.camera": video.setInput(FakeCamera())
      case "test.request": video.requestScreen()
      case "test.choose":
        let screen = FakeCamera(screen: true)
        precondition(video.beginPicker(screen))
        video.picked(screen, success: true)
      case "test.limit": video.saveTraffic(true)
      case "test.release": video.saveTraffic(false)
      case "test.off": video.stopCamera()
      case "test.allow": video.decide(true)
      case "test.end": return
      case "test.stats":
        let report = await peer.pc!.statistics()
        let audio = report.statistics.values.first {
          $0.type == "inbound-rtp" && $0.values["kind"] as? String == "audio"
        }
        send(["type": "test.stats", "audio": audio?.values["packetsReceived"] as? Int ?? 0,
          "video": await count(peer), "camera": video.camera, "remote": video.remoteCamera,
          "source": video.source.rawValue, "remoteSource": video.remoteSource.rawValue,
          "screenReady": video.screenReady, "limitHeight": video.quality.profile.height])
      default: try await peer.receive(frame, ticket: ticket)
      }
    }
  }

  static func count(_ peer: CallPeer) async -> Int {
    let report = await peer.pc!.statistics()
    return report.statistics.values.compactMap { item -> Int? in
      guard item.type == "inbound-rtp" else { return nil }
      return item.values["framesDecoded"] as? Int
    }.reduce(0, +)
  }

  // Repeat exactly the same high-detail sequence in both directions. The
  // simulator's measurements are a stress test, not a cellular data estimate.
  @MainActor
  private static func traffic(_ caller: CallPeer, _ callee: CallPeer,
    _ a: FakeCamera, _ b: FakeCamera, savings: (Bool) async throws -> Void) async throws {
    let sequence = (0..<24).map { _ in
      let buffer = RTCMutableI420Buffer(width: 1280, height: 720)
      arc4random_buf(buffer.mutableDataY, Int(buffer.strideY * buffer.height))
      memset(buffer.mutableDataU, 128, Int(buffer.strideU * buffer.chromaHeight))
      memset(buffer.mutableDataV, 128, Int(buffer.strideV * buffer.chromaHeight))
      return buffer
    }
    func play(_ loops: Int) async throws {
      for _ in 0..<loops {
        for buffer in sequence {
          a.send(buffer)
          b.send(buffer)
          try await Task.sleep(for: .milliseconds(40))
        }
      }
    }
    func bytes(_ peer: CallPeer) async -> Int {
      let report = await peer.pc!.statistics()
      return report.statistics.values.filter {
        $0.type == "inbound-rtp" && $0.values["kind"] as? String == "video"
      }.reduce(0) { $0 + ($1.values["bytesReceived"] as? Int ?? 0) }
    }
    func measure(_ limited: Bool) async throws -> (Int, Int) {
      try await savings(limited)
      try await play(3)
      let first = await bytes(caller)
      let second = await bytes(callee)
      try await play(5)
      return (await bytes(caller) - first, await bytes(callee) - second)
    }
    let standard = try await measure(false)
    let limited = try await measure(true)
    print("RTP video bytes received by caller and callee, 120 input frames: \(standard) → \(limited)")
    precondition(limited.0 > 0 && limited.1 > 0 && limited.0 < standard.0 && limited.1 < standard.1)
    try await savings(false)
  }

  @MainActor
  static func video() async throws {
    let ticket = CallTicket(ticket: "test", ice_servers: [], relay_only: false, video_enabled: true)
    let first = Inbox(), second = Inbox()
    let a = CallVideo {}, b = CallVideo {}
    let caller = CallPeer(caller: true, video: a, output: first.offer, state: first.state)
    let callee = CallPeer(caller: false, video: b, output: second.offer, state: second.state)
    defer { caller.close(); callee.close() }
    caller.mute(true)
    callee.mute(true)
    func negotiate(_ generation: Int, v2: Bool = false) async throws {
      var start: [String: Any] = ["type": "start", "generation": generation]
      if v2 { start["media_version"] = 2 }
      try await callee.receive(start, ticket: ticket)
      try await caller.receive(start, ticket: ticket)
      let sdp = first.messages.first(where: { $0["type"] as? String == "offer" })?["sdp"] as? String
      precondition(sdp?.contains("m=video") == true && sdp?.contains("H264") == true)
    }

    func pump(_ steps: Int) async throws {
      for _ in 0..<steps {
        try await first.drain(into: callee, ticket: ticket)
        try await second.drain(into: caller, ticket: ticket)
        (a.input as? FakeCamera)?.frame()
        (b.input as? FakeCamera)?.frame()
        try await Task.sleep(for: .milliseconds(50))
      }
    }

    try await negotiate(1)
    try await pump(25)
    precondition(first.connected && second.connected && a.enabled && b.enabled)
    let pc = caller.pc
    let declined = FakeCamera()
    a.setInput(declined)
    try await pump(6)
    precondition(b.remoteCamera == "requested" && a.camera == "requested")
    let unseen = await count(callee)
    precondition(unseen == 0)
    b.decide(false)
    try await pump(3)
    precondition(declined.stopped && a.camera == "off")

    a.setInput(FakeCamera())
    try await pump(3)
    b.decide(true)
    try await pump(32)
    let received = await count(callee)
    precondition(received > 1 && b.remoteTrack != nil && b.camera == "off" && a.remoteTrack == nil)
    b.setInput(FakeCamera())
    try await pump(32)
    let reverse = await count(caller)
    precondition(reverse > 1 && a.remoteTrack != nil && b.remoteTrack != nil)
    precondition(first.offers == 1 && first.frames == [1] && second.frames == [1])
    print("Consent and two-way native video verified, decoded \(received) and \(reverse) frames")

    a.limit(.medium)
    a.requestScreen()
    precondition(a.source == .camera, "Screen sharing is disabled on the legacy socket")
    try await negotiate(2, v2: true)
    precondition(!a.sending && !b.sending && a.remoteTrack == nil && b.remoteTrack == nil)
    try await pump(50)
    precondition(first.frames == [1, 2] && second.frames == [1, 2])
    precondition(a.remoteTrack != nil && b.remoteTrack != nil)
    precondition(a.quality.manual == .medium)
    b.saveTraffic(true)
    try await pump(3)
    precondition(a.quality.profile.height == 360 && b.quality.profile.height == 360)
    b.saveTraffic(false)
    try await pump(3)
    precondition(a.quality.profile.height == 480)
    if CommandLine.arguments.contains("--traffic") {
      a.limit(.auto)
      try await traffic(caller, callee, a.input as! FakeCamera, b.input as! FakeCamera) { limited in
        b.saveTraffic(limited)
        try await pump(3)
        precondition(a.quality.profile.height == (limited ? 360 : 2160) && b.quality.level == a.quality.level)
      }
    }

    a.requestScreen()
    try await pump(8)
    precondition(b.remoteCamera == "requested" && b.remoteTrack == nil && b.camera == "on")
    precondition(a.source == .screen && !a.screenReady && !a.sending)
    let premature = FakeCamera(screen: true)
    precondition(!a.beginPicker(premature) && premature.stopped)
    b.decide(true)
    try await pump(3)
    precondition(a.screenReady)
    let screen = FakeCamera(screen: true)
    precondition(a.beginPicker(screen))
    a.picked(screen, success: true)
    // Let the only desktop frame arrive over RTP while signaling is delayed.
    // The viewer must see nothing until "on", even on an already mounted view.
    let on = first.messages.first { $0["state"] as? String == "on" }!
    screen.frame()
    try await Task.sleep(for: .milliseconds(750))
    precondition(b.remoteTrack == nil && b.remoteScreen == nil && b.remoteCamera == "off")
    try await first.drain(into: callee, ticket: ticket)
    guard let cached = b.remoteScreen else { fatalError("Missing first static screen frame after late on") }
    let mini = ScreenView(), full = ScreenView()
    cached.add(mini)
    cached.remove(mini)
    cached.add(full)
    precondition(mini.timestamp != nil && mini.timestamp == full.timestamp && full.size.width > 0)
    var paused = on
    paused["state"] = "paused"
    try await callee.receive(paused, ticket: ticket)
    precondition(!cached.ready && b.remoteTrack == nil && b.remoteScreen == nil)
    try await callee.receive(on, ticket: ticket)
    precondition(b.remoteScreen == nil)
    try await pump(35)
    precondition(b.remoteSource == .screen && b.remoteTrack != nil && a.localTrack == nil)
    precondition(a.remoteTrack != nil && b.camera == "on")
    let report = await callee.pc!.statistics()
    var stats = CallStatistics()
    let snapshot = stats.read(report, network: VideoNetwork.read(report))
    precondition((snapshot["received"] as? Double ?? 0) > 0)
    precondition((snapshot["videoIn"] as? [String: Any])?["codec"] != nil)
    precondition(snapshot["route"] as? String == "direct")
    let resumed = b.remoteScreen!
    b.decide(false)
    precondition(!resumed.ready && b.remoteScreen == nil)
    try await pump(5)
    precondition(screen.stopped && !a.sending && b.remoteTrack == nil)
    a.requestScreen()
    b.requestScreen()
    try await pump(5)
    precondition(a.source == .screen && b.source == .none && b.remoteCamera == "requested")
    b.decide(true)
    try await pump(3)
    let late = FakeCamera(screen: true)
    precondition(a.beginPicker(late))
    b.decide(false)
    try await pump(3)
    a.picked(late, success: true)
    precondition(late.stopped && a.input == nil && a.source == .none)
    a.stopCamera()
    b.stopCamera()
    precondition(a.remoteTrack == nil && b.remoteTrack == nil && !a.sending && !b.sending)
    // Let queued packets and pending decodes drain before checking that the
    // counters stopped. WebRTC can expire old inbound SSRCs after a switch.
    try await pump(8)
    var halted = await count(callee)
    for _ in 0..<4 {
      try await pump(8)
      let after = await count(callee)
      if after <= halted { break }
      halted = after
    }
    try await pump(8)
    let after = await count(callee)
    precondition(after <= halted && a.remoteTrack == nil && b.remoteTrack == nil)
    precondition(first.offers == 2 && first.connected && second.connected && pc === caller.pc)
    precondition(pc!.senders.filter({ $0.track is RTCAudioTrack }).count == 1)
    precondition(pc!.senders.allSatisfy { !($0.track is RTCVideoTrack) })
    a.requestScreen()
    try await pump(3)
    b.decide(true)
    try await pump(3)
    let interrupted = FakeCamera(screen: true)
    precondition(a.beginPicker(interrupted))
    a.picked(interrupted, success: true)
    try await pump(5)
    try await caller.receive(["type": "peer_left", "generation": 1], ticket: ticket)
    precondition(!interrupted.stopped && a.canShare)
    try await caller.receive(["type": "peer_left", "generation": 2], ticket: ticket)
    try await callee.receive(["type": "peer_left", "generation": 2], ticket: ticket)
    a.requestScreen()
    precondition(interrupted.stopped && !a.canShare && !b.canShare && b.remoteTrack == nil && a.source == .none)
    try await negotiate(3)
    try await pump(10)
    precondition(interrupted.stopped && !a.mediaV2 && !b.mediaV2 && a.source == .none && b.remoteSource == .none)
    print("Native restart, limits, screen consent, withdrawal and legacy fallback verified")
  }

  static func policy() {
    let turn = CallTicket.Server(urls: ["turns:turn.test"], username: "test", credential: "test")
    let ticket = CallTicket(ticket: "test", ice_servers: [turn], relay_only: false, video_enabled: nil)
    precondition(!ticket.refreshICE(after: .seconds(2999)))
    precondition(ticket.refreshICE(after: .seconds(3000)))
    let stun = CallTicket.Server(urls: ["stun:stun.test"], username: nil, credential: nil)
    let direct = CallTicket(ticket: "test", ice_servers: [stun], relay_only: false, video_enabled: true)
    precondition(!direct.refreshICE(after: .seconds(7200)))
    var quality = VideoQuality()
    let ultra = quality.profile
    precondition(ultra.width == 3840 && ultra.height == 2160 && ultra.bitrate == 50_000_000)
    precondition(ultra.fps == 120 && ultra.screenFPS == 120)
    precondition(VideoQuality.profiles.map(\.screenSide) == [3840, 2560, 1920, 1280, 1280, 854])
    precondition(VideoQuality.profiles.map(\.screenShortSide) == [2160, 1440, 1080, 720, 1280, 854])
    precondition(VideoQuality.profiles.map(\.screenFPS) == [120, 60, 60, 15, 10, 6])
    for level in 1...VideoQuality.profiles.count {
      for _ in 1...3 { _ = quality.update(VideoNetwork(rtt: 1)) }
      precondition(quality.level == level)
    }
    precondition(quality.paused)
    for _ in 1...5 { _ = quality.update(VideoNetwork(rtt: 0.1)) }
    precondition(!quality.paused && quality.profile.height == 360)
    for _ in 1...25 { _ = quality.update(VideoNetwork(route: "relay", rtt: 0.1)) }
    precondition(quality.profile == ultra)
    for limit in [VideoLimit.hd, .fullHD, .quadHD] {
      quality.manual = limit
      precondition(String(quality.profile.height) + "p" == limit.rawValue)
      precondition(limit.receiveLimit == .auto)
    }
    quality.manual = .medium
    quality.remote = .low
    precondition(quality.profile.height == 360)
    quality.remote = .auto
    quality.saving = true
    precondition(quality.profile.height == 360)
    quality.saving = false
    _ = quality.update(VideoNetwork(route: "direct", rtt: 0.1))
    precondition(quality.profile.height == 480)
    quality.manual = .auto
    precondition(quality.level == 0)
    let hd120 = CameraMode(width: 1920, height: 1080, rates: [24...240], limit: ultra)!
    precondition(hd120.fps == 120 && hd120.level == 0)
    let hd30 = CameraMode(width: 1280, height: 720, rates: [24...30], limit: ultra)!
    precondition(hd30.fps == 30 && hd30.level == VideoLimit.hd.level)
    precondition(CameraMode(width: 1920, height: 1080, rates: [240...240], limit: ultra) == nil)
    precondition(ultra.fit(width: 1280, height: 720) == (1280, 720))
    precondition(ultra.fit(width: 3240, height: 4320) == (2160, 2880))
    for _ in 1...3 { _ = quality.update(VideoNetwork(rtt: 0.1, available: 12_500_000), camera: hd120) }
    precondition(quality.profile == ultra)
    for _ in 1...3 { _ = quality.update(VideoNetwork(rtt: 0.1, available: 1_000_000)) }
    precondition(quality.profile.height == 720)
    for _ in 1...5 { _ = quality.update(VideoNetwork(rtt: 0.1, available: 60_000_000)) }
    precondition(quality.profile.height == 1080)
    let weak = VideoNetwork(rtt: 0.1, available: 150_000)
    for _ in 1...3 { _ = quality.update(weak) }
    precondition(quality.profile.height == 360 && !quality.paused)
    for _ in 1...3 { _ = quality.update(weak) }
    precondition(quality.paused)
    for _ in 1...5 { _ = quality.update(weak) }
    precondition(quality.paused)
    for _ in 1...5 { _ = quality.update(VideoNetwork(rtt: 0.1, available: 500_000)) }
    precondition(quality.profile.height == 360 && !quality.paused)
    precondition(VideoSavings.mobile.active(cellular: true, expensive: false, constrained: false))
    precondition(VideoSavings.mobile.active(cellular: false, expensive: true, constrained: false))
    precondition(VideoSavings.mobile.active(cellular: false, expensive: false, constrained: true))
    precondition(!VideoSavings.mobile.active(cellular: false, expensive: false, constrained: false))
    precondition(!VideoSavings.off.active(cellular: true, expensive: true, constrained: true))
  }

  static func wire() throws {
    let data = try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1]))
    let samples = try JSONSerialization.jsonObject(with: data) as! [String: [[String: Any]]]
    for frame in samples["valid"]! {
      let parsed = CallMediaState.parse(frame, v2: true)!
      precondition((parsed.frame(v2: true) as NSDictionary).isEqual(to: frame))
      precondition(CallMediaState.parse(frame, v2: false) == nil)
    }
    for frame in samples["invalid"]! {
      precondition(CallMediaState.parse(frame, v2: true) == nil)
    }
    var frame = samples["valid"]!.first!
    for limit in [VideoLimit.hd, .fullHD, .quadHD] {
      frame["receive_limit"] = limit.rawValue
      precondition(CallMediaState.parse(frame, v2: true) == nil)
    }
  }

  static func counters() {
    var stats = CallStatistics()
    func receive(_ time: Double, _ bytes: Double, _ packets: Double, _ lost: Double) -> [String: Double] {
      stats.update(key: "stream", outbound: false, sample:
        .init(time: time, bytes: bytes, packets: packets, lost: lost, frames: nil))
    }
    precondition(receive(1, 2000, 100, 1).isEmpty)
    let delta = receive(3, 12000, 195, 6)
    precondition(delta["kbps"] == 40 && delta["loss"] == 5)
    precondition(stats.received == 12000 && stats.sent == 0)
    precondition(receive(4, 500, 20, 0).isEmpty)
    precondition(stats.received == 12500)
    stats.resetStreams()
    precondition(receive(5, 800, 30, 0).isEmpty)
    precondition(stats.received == 13300)
  }

  static func screenConsent() {
    let video = CallVideo {}
    var sent: [[String: Any]] = []
    func offer(_ id: String, _ generation: Int) {
      video.receive(CallMediaState(generation: generation, source: .screen, state: "requested",
        request: id, reply: nil, receive: false, limit: .auto).frame(v2: true))
    }
    let first = UUID().wire, second = UUID().wire
    video.start(generation: 1, relay: false, v2: true) { sent.append($0) }
    offer(first, 1)
    let original = video.remoteRequest!
    precondition(original == "1:\(first)")
    offer(second, 1)
    let replaced = video.remoteRequest!
    video.decide(true, remoteRequest: original)
    video.decide(true, remoteRequest: replaced, at: .now.advanced(by: .seconds(21)))
    precondition(video.remoteCamera == "requested" && sent.last?["receive"] as? Bool == false)
    video.suspend()
    precondition(video.remoteRequest == nil)
    video.start(generation: 2, relay: false, v2: true) { sent.append($0) }
    offer(second, 2)
    video.decide(true, remoteRequest: replaced)
    precondition(video.remoteCamera == "requested")
    let current = video.remoteRequest!
    precondition(current == "2:\(second)")
    video.decide(true, remoteRequest: current)
    video.decide(false, remoteRequest: replaced)
    precondition(video.remoteRequest == current && sent.last?["receive"] as? Bool == true)
    video.decide(false, remoteRequest: current, at: .now.advanced(by: .seconds(21)))
    video.decide(true, remoteRequest: current)
    precondition(video.remoteRequest == nil && sent.last?["receive"] as? Bool == false)
    video.close()
  }

  static func consent() {
    let video = CallVideo {}
    let preview = FakeCamera()
    video.setInput(preview)
    video.selected(video: false)
    precondition(preview.stopped && video.camera == "off")
    var sent: [[String: Any]] = []
    video.start(generation: 2, relay: false) { sent.append($0) }
    let id = UUID().wire
    func receive(_ state: [String: Any]) {
      video.receive(["type": "media", "receive": false].merging(state) { _, value in value })
    }
    receive(["generation": 2, "request_id": id, "camera": "requested"])
    precondition(video.remoteCamera == "requested" && video.input == nil)
    video.decide(true)
    precondition(video.remoteCamera == "off" && video.input == nil)
    precondition(sent.last?["reply_to"] as? String == id)
    precondition(sent.last?["receive"] as? Bool == true)
    video.suspend()
    video.start(generation: 3, relay: false) { sent.append($0) }
    receive(["generation": 3, "camera": "off"])
    receive(["generation": 3, "camera": "requested", "request_id": UUID().wire])
    precondition(video.remoteCamera == "requested", "New request after an interrupted stream needs a decision")
    video.decide(false)
    video.setInput(FakeCamera())
    let previous = sent.last?["request_id"] as! String
    video.stopCamera()
    video.setInput(FakeCamera())
    receive(["generation": 3, "camera": "off", "reply_to": previous, "receive": false])
    let current = sent.last?["request_id"] as! String
    precondition(current != previous)
    receive(["generation": 1, "camera": "off", "reply_to": current, "receive": false])
    precondition(video.camera == "requested")
    let epoch = video.permissionEpoch
    video.unavailable()
    precondition(video.permissionEpoch != epoch && video.input == nil && !video.enabled)
    video.close()
    precondition(video.input == nil)
  }

  @MainActor
  static func main() async throws {
    let audio = RTCAudioSession.sharedInstance()
    audio.useManualAudio = true
    audio.isAudioEnabled = false
    if CommandLine.arguments.count == 3, let url = URL(string: CommandLine.arguments[1]), url.scheme == "ws" {
      try await browser(url, caller: CommandLine.arguments[2] == "caller")
      return
    }
    let ticket = CallTicket(ticket: "test", ice_servers: [], relay_only: false, video_enabled: nil)
    let first = Inbox(), second = Inbox()
    let caller = CallPeer(caller: true, video: CallVideo {}, output: first.offer, state: first.state)
    let callee = CallPeer(caller: false, video: CallVideo {}, output: second.offer, state: second.state)
    caller.mute(true)
    callee.mute(true)
    for generation in 1...2 {
      let start: [String: Any] = ["type": "start", "generation": generation]
      try await callee.receive(start, ticket: ticket)
      try await caller.receive(start, ticket: ticket)
      guard let sdp = first.messages.first(where: { $0["type"] as? String == "offer" })?["sdp"] as? String,
        sdp.contains("m=audio"), !sdp.contains("m=video") else { fatalError("Expected audio-only offer") }
      let deadline = ContinuousClock.now.advanced(by: .seconds(15))
      while ContinuousClock.now < deadline {
        try await first.drain(into: callee, ticket: ticket)
        try await second.drain(into: caller, ticket: ticket)
        if first.connected && second.connected && first.routes[generation] != nil && second.routes[generation] != nil {
          break
        }
        try await Task.sleep(for: .milliseconds(50))
      }
      precondition(first.connected && second.connected, "Both peers should establish a direct connection")
      precondition(first.routes[generation] == "direct" && second.routes[generation] == "direct")
      precondition(!audio.isAudioEnabled)
      print("Connected native voice peers in generation \(generation)")
    }
    caller.close()
    callee.close()
    policy()
    try wire()
    counters()
    consent()
    screenConsent()
    try await video()
    try await CallFrameTests.run()
    precondition(!audio.isAudioEnabled)
  }
}
