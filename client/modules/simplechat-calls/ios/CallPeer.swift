import Foundation
import WebRTC

// All mutations and socket sends run on the main queue. WebRTC delivers
// delegates on its own thread, sometimes after a call has already finished.
final class CallPeer: NSObject, RTCPeerConnectionDelegate {
  private static let factory: RTCPeerConnectionFactory = {
    RTCInitializeSSL()
    return RTCPeerConnectionFactory()
  }()

  private let caller: Bool
  private let output: ([String: Any]) -> Void
  private let state: (RTCPeerConnectionState) -> Void
  private var pc: RTCPeerConnection?
  private var track: RTCAudioTrack?
  private var generation: Int?
  private var reported: Int?
  private var awaitingRemote = true
  private var early = [RTCIceCandidate]()
  private var muted = false

  init(caller: Bool, output: @escaping ([String: Any]) -> Void, state: @escaping (RTCPeerConnectionState) -> Void) {
    self.caller = caller
    self.output = output
    self.state = state
    super.init()
  }

  func mute(_ value: Bool) {
    muted = value
    track?.isEnabled = !value
  }

  func close() {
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
    close()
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
    return peer
  }

  @MainActor
  func receive(_ frame: [String: Any], ticket: CallTicket) async throws {
    guard let type = frame["type"] as? String, let version = frame["generation"] as? Int else { return }
    if type == "start" {
      if let generation, version <= generation { return }
      let restart = pc != nil
      let peer = try setup(ticket)
      generation = version
      awaitingRemote = true
      early.removeAll()
      if caller {
        if restart { peer.restartIce() }
        try await publish(peer, offer: true, version: version)
      }
      return
    }
    guard let peer = pc, version == generation else { return }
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
    if !caller { try await publish(peer, offer: false, version: version) }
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
    // Candidate addresses must never leave the device through analytics.
    peer.statistics { [weak self] report in
      let items = report.statistics
      var route = "unknown"
      for transport in items.values where transport.type == "transport" {
        guard let pairID = transport.values["selectedCandidatePairId"] as? String,
          let pair = items[pairID] else { continue }
        let types = ["localCandidateId", "remoteCandidateId"].compactMap { key -> String? in
          guard let id = pair.values[key] as? String else { return nil }
          return items[id]?.values["candidateType"] as? String
        }
        if types.contains("relay") { route = "relay"; break }
        if types.count == 2 { route = "direct" }
      }
      DispatchQueue.main.async { [weak self, route] in
        guard let self, self.pc === peer, self.generation == version else { return }
        self.output(["type": "connected", "generation": version, "route": route])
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
