// From client/ on macOS 27.3+: swiftc modules/call-activities/ios/CallActivity{Attributes,Policy}.swift tests/CallActivityTests.swift -o /tmp/call-activities && /tmp/call-activities
import Foundation

@main
struct CallActivityTests {
  static func main() throws {
    let waiting = AdmissionActivityAttributes.ContentState(status: "waiting", expiresAt: 120)
    precondition(waiting.retainUntil == 150)
    precondition(AdmissionActivityAttributes.ContentState(status: "approved", expiresAt: 140).retainUntil == 140)
    let muted = CallActivityPolicy.Controls(phase: "connected", mic: false, micAvailable: true, sharing: false)
    var policy = CallActivityPolicy()
    policy.observe(muted)
    let before = policy.version
    policy.observe(muted)
    precondition(policy.version == before)
    precondition(policy.begin("micOff", version: before) == nil)
    precondition(policy.begin("micOn", version: before) == .microphone(true))
    precondition(policy.begin("micOn", version: policy.version) == nil)
    policy.finish()
    var live = muted
    live.mic = true
    policy.observe(live)
    policy.observe(muted) // Host mute after a local unmute.
    precondition(policy.begin("micOn", version: before) == nil)
    let interrupted = policy.version
    var unavailable = muted
    unavailable.micAvailable = false
    policy.observe(unavailable)
    precondition(policy.begin("micOn", version: policy.version) == nil)
    policy.observe(muted)
    precondition(policy.begin("micOn", version: interrupted) == nil)
    policy.observe(live)
    precondition(policy.begin("micOff", version: policy.version) == .microphone(false))
    policy.finish()

    var screen = live
    screen.sharing = true
    policy.observe(screen)
    let oldShare = policy.version
    precondition(policy.begin("micOff", version: oldShare) == nil)
    policy.observe(live)
    precondition(policy.begin("stopScreen", version: policy.version) == nil)
    policy.observe(screen)
    precondition(policy.begin("stopScreen", version: oldShare) == nil)
    screen.phase = "reconnecting"
    policy.observe(screen)
    precondition(policy.begin("stopScreen", version: policy.version) == nil)
    screen.phase = "paused"
    policy.observe(screen)
    let beforeHide = policy.version
    policy.invalidate()
    precondition(policy.begin("stopScreen", version: beforeHide) == nil)
    precondition(policy.begin("stopScreen", version: policy.version) == .stopScreen)

    for status in ["waiting", "approved", "ended"] {
      let wire = #"{"status":"\#(status)","expiresAt":1800000030}"#
      let state = try JSONDecoder().decode(AdmissionActivityAttributes.ContentState.self, from: Data(wire.utf8))
      precondition(state.status == status && state.expiresAt == 1800000030)
    }
    print("Call activity controls and admission payloads verified")
  }
}
