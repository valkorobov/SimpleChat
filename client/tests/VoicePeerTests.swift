// Run with tests/check-voice-peer.sh on a booted iOS simulator. Calls use
// local candidates only. Neither WebRTC participant activates the microphone.
import Foundation
import WebRTC

private final class Inbox {
  var messages = [[String: Any]]()
  var connected = false
  var routes = [Int: String]()

  func offer(_ message: [String: Any]) {
    if message["type"] as? String == "connected" {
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
  @MainActor
  static func main() async throws {
    let audio = RTCAudioSession.sharedInstance()
    audio.useManualAudio = true
    audio.isAudioEnabled = false
    let ticket = CallTicket(ticket: "test", ice_servers: [], relay_only: false)
    let first = Inbox(), second = Inbox()
    let caller = CallPeer(caller: true, output: first.offer, state: first.state)
    let callee = CallPeer(caller: false, output: second.offer, state: second.state)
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
  }
}
