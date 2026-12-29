import ActivityKit
import Foundation

// Only an opaque per-activity id crosses the widget boundary. In particular,
// the extension never receives a call link, room id, session or media ticket.
struct CallActivityAttributes: ActivityAttributes {
  let id: String
  let kind: String

  struct ContentState: Codable, Hashable {
    let startedAt: Date
    let participants: Int
    let mic: Bool
    let micAvailable: Bool
    let sharing: Bool
    let phase: String
    let waiting: Int
    let version: Int
  }
}

// APNs replaces the entire state. Admission pushes are scoped to a separate
// activity and can never overwrite local microphone or screen controls.
struct AdmissionActivityAttributes: ActivityAttributes {
  let id: String

  struct ContentState: Codable, Hashable {
    let status: String
    let expiresAt: Int  // Unix seconds, shared with Notifications

    // A decision just before the deadline can add 30 seconds. The system
    // marks the old card stale while we wait for a push or a lobby refresh.
    var retainUntil: TimeInterval {
      TimeInterval(expiresAt) + (status == "waiting" ? 30 : 0)
    }
  }
}
