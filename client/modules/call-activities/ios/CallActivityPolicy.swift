import Foundation

public enum CallActivityControl: Equatable {
  case microphone(Bool)
  case stopScreen
}

// Participant count changes don't invalidate a tap. A mute, interruption,
// reconnect, new screen publication or consumed command always does.
struct CallActivityPolicy {
  struct Controls: Equatable {
    var phase: String
    var mic: Bool
    var micAvailable: Bool
    var sharing: Bool
  }

  private(set) var version = Int.random(in: 1...Int(Int32.max))
  private(set) var controls: Controls?
  private(set) var busy = false

  mutating func observe(_ state: Controls) {
    if controls != state {
      controls = state
      version += 1
    }
  }

  mutating func begin(_ name: String, version supplied: Int) -> CallActivityControl? {
    guard !busy, version == supplied, let controls else { return nil }
    let action: CallActivityControl
    switch name {
    case "stopScreen":
      guard controls.sharing && ["connected", "paused"].contains(controls.phase) else { return nil }
      action = .stopScreen
    case "micOn", "micOff":
      let enabled = name == "micOn"
      guard controls.phase == "connected", !controls.sharing, controls.micAvailable,
        controls.mic != enabled else { return nil }
      action = .microphone(enabled)
    default: return nil
    }
    version += 1
    busy = true
    return action
  }

  mutating func finish() { busy = false }
  mutating func invalidate() { version += 1 }
}
