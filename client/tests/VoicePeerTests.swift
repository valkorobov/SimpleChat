// Run with tests/check-voice-peer.sh on a booted iOS simulator. Calls use
// local candidates only. Neither WebRTC participant activates the microphone.
import Foundation
import WebRTC

private final class FakeCamera: VideoInput {
  let front = true
  let source = CallPeer.factory.videoSource()
  lazy var track = CallPeer.factory.videoTrack(with: source, trackId: UUID().wire)
  private lazy var capturer = RTCVideoCapturer(delegate: source)
  private var shade: UInt8 = 0
  private(set) var stopped = false

  func frame() {
    guard !stopped else { return }
    let buffer = RTCMutableI420Buffer(width: 320, height: 240)
    shade &+= 9
    memset(buffer.mutableDataY, Int32(shade), Int(buffer.strideY * buffer.height))
    memset(buffer.mutableDataU, 128, Int(buffer.strideU * buffer.chromaHeight))
    memset(buffer.mutableDataV, 128, Int(buffer.strideV * buffer.chromaHeight))
    let frame = RTCVideoFrame(buffer: buffer, rotation: ._0, timeStampNs: Int64(DispatchTime.now().uptimeNanoseconds))
    source.capturer(capturer, didCapture: frame)
  }

  func stop() { stopped = true }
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
      case "test.off": video.stopCamera()
      case "test.allow": video.decide(true)
      case "test.end": return
      case "test.stats":
        let report = await peer.pc!.statistics()
        let audio = report.statistics.values.first {
          $0.type == "inbound-rtp" && $0.values["kind"] as? String == "audio"
        }
        send(["type": "test.stats", "audio": audio?.values["packetsReceived"] as? Int ?? 0,
          "video": await count(peer), "camera": video.camera, "remote": video.remoteCamera])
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
    func negotiate(_ generation: Int) async throws {
      let start: [String: Any] = ["type": "start", "generation": generation]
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

    try await negotiate(2)
    precondition(!a.sending && !b.sending && a.remoteTrack == nil && b.remoteTrack == nil)
    try await pump(50)
    precondition(first.frames == [1, 2] && second.frames == [1, 2])
    precondition(a.remoteTrack != nil && b.remoteTrack != nil)
    a.stopCamera()
    b.stopCamera()
    try await pump(8)
    let halted = await count(callee)
    try await pump(8)
    let after = await count(callee)
    precondition(after == halted && a.remoteTrack == nil && b.remoteTrack == nil)
    precondition(first.offers == 2 && first.connected && second.connected && pc === caller.pc)
    precondition(pc!.senders.filter({ $0.track is RTCAudioTrack }).count == 1)
    precondition(pc!.senders.allSatisfy { !($0.track is RTCVideoTrack) })
    print("Native video restart and return to voice verified")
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
    for level in 1...3 {
      for _ in 1...3 { _ = quality.update(VideoNetwork(rtt: 1)) }
      precondition(quality.level == level)
    }
    precondition(quality.paused)
    for _ in 1...5 { _ = quality.update(VideoNetwork(rtt: 0.1)) }
    precondition(!quality.paused && quality.level == 2)
    for _ in 1...10 { _ = quality.update(VideoNetwork(route: "relay", rtt: 0.1)) }
    precondition(quality.level == 1)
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
    let request: [String: Any] = ["type": "media", "generation": 2, "request_id": id, "camera": "requested"]
    video.receive(request)
    precondition(video.remoteCamera == "requested" && video.input == nil)
    video.decide(true)
    precondition(video.remoteCamera == "off" && video.input == nil)
    precondition(sent.last?["reply_to"] as? String == id)
    precondition(sent.last?["receive"] as? Bool == true)
    video.suspend()
    video.start(generation: 3, relay: false) { sent.append($0) }
    video.receive(["generation": 3, "camera": "off"])
    video.receive(["generation": 3, "camera": "requested", "request_id": UUID().wire])
    precondition(video.remoteCamera == "requested", "New request after an interrupted stream needs a decision")
    video.decide(false)
    video.setInput(FakeCamera())
    let previous = sent.last?["request_id"] as! String
    video.stopCamera()
    video.setInput(FakeCamera())
    video.receive(["generation": 3, "camera": "off", "reply_to": previous, "receive": false])
    let current = sent.last?["request_id"] as! String
    precondition(current != previous)
    video.receive(["generation": 1, "camera": "off", "reply_to": current, "receive": false])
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
    if CommandLine.arguments.count == 3, let url = URL(string: CommandLine.arguments[1]) {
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
    consent()
    try await video()
    precondition(!audio.isAudioEnabled)
  }
}
