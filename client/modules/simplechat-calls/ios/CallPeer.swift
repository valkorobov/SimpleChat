import Foundation
import WebRTC

// All mutations and socket sends run on the main queue. WebRTC delivers
// delegates on its own thread, sometimes after a call has already finished.
final class CallPeer: NSObject, RTCPeerConnectionDelegate {
  static let factory: RTCPeerConnectionFactory = {
    RTCInitializeSSL()
    return RTCPeerConnectionFactory(encoderFactory: RTCDefaultVideoEncoderFactory(),
      decoderFactory: RTCDefaultVideoDecoderFactory())
  }()

  private let caller: Bool
  private let output: ([String: Any]) -> Void
  private let state: (RTCPeerConnectionState) -> Void
  private(set) var pc: RTCPeerConnection?
  private var track: RTCAudioTrack?
  private var generation: Int?
  private var reported: Int?
  private var awaitingRemote = true
  private var early = [RTCIceCandidate]()
  private var muted = false
  private let video: CallVideo
  private var audioOnly = false
  private var monitor = ContinuousClock.now
  private var stats = CallStatistics()

  init(caller: Bool, video: CallVideo, output: @escaping ([String: Any]) -> Void,
    state: @escaping (RTCPeerConnectionState) -> Void) {
    self.caller = caller
    self.video = video
    self.output = output
    self.state = state
    super.init()
  }

  func mute(_ value: Bool) {
    muted = value
    track?.isEnabled = !value
  }

  func close() {
    video.close()
    reset()
  }

  private func reset() {
    stats.resetStreams()
    generation = nil
    track?.isEnabled = false
    track = nil
    pc?.delegate = nil
    pc?.close()
    pc = nil
    early.removeAll()
  }

  private func setup(_ ticket: CallTicket) throws -> RTCPeerConnection {
    let config = RTCConfiguration()
    config.sdpSemantics = .unifiedPlan
    config.iceTransportPolicy = ticket.relay_only ? .relay : .all
    config.continualGatheringPolicy = .gatherContinually
    config.iceServers = ticket.ice_servers.map {
      RTCIceServer(urlStrings: $0.urls, username: $0.username, credential: $0.credential)
    }
    if let current = pc, current.signalingState == .stable, current.setConfiguration(config) {
      return current
    }
    reset()
    let constraints = RTCMediaConstraints(mandatoryConstraints: nil, optionalConstraints: nil)
    let factory = Self.factory
    guard let peer = factory.peerConnection(with: config, constraints: constraints, delegate: self) else {
      throw CallError.unavailable
    }
    let audio = factory.audioTrack(withTrackId: "audio")
    audio.isEnabled = !muted
    guard peer.add(audio, streamIds: ["voice"]) != nil else {
      peer.close()
      throw CallError.unavailable
    }
    pc = peer
    track = audio
    if caller, ticket.video_enabled == true, !audioOnly {
      _ = peer.addTransceiver(of: .video)
    }
    return peer
  }

  @MainActor
  func receive(_ frame: [String: Any], ticket: CallTicket, extensions: Bool = true) async throws {
    guard let type = frame["type"] as? String, let version = frame["generation"] as? Int else { return }
    do {
      try await receive(frame, type: type, version: version, ticket: ticket, extensions: extensions)
    } catch {
      guard ticket.video_enabled == true, !audioOnly, generation == version else { throw error }
      // One audio-only retry if the devices cannot negotiate a video m-line.
      audioOnly = true
      video.unavailable()
      reset()
      output(["type": "restart", "generation": version])
    }
  }

  @MainActor
  private func receive(_ frame: [String: Any], type: String, version: Int,
    ticket: CallTicket, extensions: Bool) async throws {
    if type == "start" {
      if let generation, version <= generation { return }
      video.suspend()
      let restart = pc != nil
      let peer = try setup(ticket)
      generation = version
      if ticket.video_enabled == true, !audioOnly {
        video.start(generation: version, relay: ticket.relay_only,
          v2: extensions && frame["media_version"] as? Int == 2, caller: caller, output: output)
      } else {
        video.unavailable()
      }
      awaitingRemote = true
      early.removeAll()
      if caller {
        if restart { peer.restartIce() }
        try await publish(peer, offer: true, version: version)
      }
      return
    }
    guard let peer = pc, version == generation else { return }
    if type == "peer_left" { return video.peerLeft(generation: version) }
    if type == "media" || type == "media_v2" { return video.receive(frame) }
    if type == "ice" {
      guard let text = frame["candidate"] as? String, !text.isEmpty else { return }
      let candidate = RTCIceCandidate(sdp: text, sdpMLineIndex: frame["sdpMLineIndex"] as? Int32 ?? 0,
        sdpMid: frame["sdpMid"] as? String)
      if awaitingRemote {
        if early.count < 128 { early.append(candidate) }
      } else {
        try? await peer.add(candidate)
      }
      return
    }
    guard type == (caller ? "answer" : "offer"), awaitingRemote, let text = frame["sdp"] as? String else { return }
    let remote = RTCSessionDescription(type: caller ? .answer : .offer, sdp: text)
    try await peer.setRemoteDescription(remote)
    guard peer === pc, version == generation else { return }
    awaitingRemote = false
    let pending = early
    early.removeAll()
    for candidate in pending { try? await peer.add(candidate) }
    guard peer === pc, version == generation else { return }
    let transceiver = peer.transceivers.first { $0.mediaType == .video && !$0.isStopped }
    let allowVideo = ticket.video_enabled == true && !audioOnly
    if !caller {
      var error: NSError?
      transceiver?.setDirection(allowVideo ? .sendRecv : .inactive, error: &error)
      if let error { throw error }
      try await publish(peer, offer: false, version: version)
    }
    guard peer === pc, version == generation else { return }
    if allowVideo {
      if let transceiver { video.bind(transceiver) }
      else { video.unavailable() }
    }
    reportConnection(peer)
  }

  @MainActor
  private func publish(_ peer: RTCPeerConnection, offer: Bool, version: Int) async throws {
    let constraints = RTCMediaConstraints(mandatoryConstraints: nil, optionalConstraints: nil)
    let description: RTCSessionDescription
    if offer { description = try await peer.offer(for: constraints) }
    else { description = try await peer.answer(for: constraints) }
    guard peer === pc, generation == version else { return }
    try await peer.setLocalDescription(description)
    guard peer === pc, generation == version else { return }
    output(["type": offer ? "offer" : "answer", "sdp": description.sdp, "generation": version])
  }

  func peerConnection(_ peer: RTCPeerConnection, didGenerate candidate: RTCIceCandidate) {
    DispatchQueue.main.async { [weak self] in
      guard let self, self.pc === peer, let generation = self.generation else { return }
      self.output(["type": "ice", "generation": generation, "candidate": candidate.sdp,
        "sdpMid": candidate.sdpMid as Any, "sdpMLineIndex": candidate.sdpMLineIndex])
    }
  }

  func peerConnection(_ peer: RTCPeerConnection, didChange newState: RTCPeerConnectionState) {
    DispatchQueue.main.async { [weak self] in
      guard let self, self.pc === peer else { return }
      self.state(newState)
      if newState == .connected { self.reportConnection(peer) }
    }
  }

  private func reportConnection(_ peer: RTCPeerConnection) {
    guard let version = generation, version != reported, !awaitingRemote,
      peer === pc, peer.connectionState == .connected else { return }
    reported = version
    measure(peer, version: version, connected: true)
  }

  func tick() {
    video.tick()
    guard video.sending || video.diagnostics, let peer = pc, let version = generation,
      monitor.duration(to: .now) >= .seconds(2) else { return }
    measure(peer, version: version)
  }

  // One WebRTC report per tick for adaptation and the optional local panel.
  private func measure(_ peer: RTCPeerConnection, version: Int, connected: Bool = false) {
    monitor = .now
    let paused = video.camera == "paused"
    peer.statistics { [weak self] report in
      let network = VideoNetwork.read(report, paused: paused)
      DispatchQueue.main.async { [weak self] in
        guard let self, self.pc === peer, self.generation == version else { return }
        if connected {
          self.output(["type": "connected", "generation": version, "route": network.route])
        }
        let snapshot = self.stats.read(report, network: network)
        self.video.adapt(network, stats: snapshot)
      }
    }
  }

  func peerConnection(_ peer: RTCPeerConnection, didChange newState: RTCSignalingState) {}
  func peerConnection(_ peer: RTCPeerConnection, didChange newState: RTCIceConnectionState) {}
  func peerConnection(_ peer: RTCPeerConnection, didChange newState: RTCIceGatheringState) {}
  func peerConnection(_ peer: RTCPeerConnection, didAdd stream: RTCMediaStream) {}
  func peerConnection(_ peer: RTCPeerConnection, didRemove stream: RTCMediaStream) {}
  func peerConnection(_ peer: RTCPeerConnection, didRemove candidates: [RTCIceCandidate]) {}
  func peerConnection(_ peer: RTCPeerConnection, didOpen channel: RTCDataChannel) { channel.close() }
  func peerConnectionShouldNegotiate(_ peer: RTCPeerConnection) {}
}
