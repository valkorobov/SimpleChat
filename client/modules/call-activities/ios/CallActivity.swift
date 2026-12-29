import ActivityKit
import UIKit

private typealias LocalCard = Activity<CallActivityAttributes>

public enum CallActivityActions {
  @MainActor public static func perform(id: String, version: Int, action: String) async {
    guard let owner = ActivityCenter.shared.media, owner.id == id else { return }
    await owner.perform(action, version: version)
  }
}

// Owned by a single native media session. ActivityKit is only a projection:
// ending/dismissing the projection must never disconnect the call.
@MainActor public final class CallActivity {
  let id: String
  let personal: Bool
  private let start: Date
  private let command: @MainActor (CallActivityControl) async -> Void
  private var controls = CallActivityPolicy()
  private var participants = 0
  private var waiting = 0
  private var queueDeadline: Date?
  private var queueExpiry: Task<Void, Never>?
  private var renewal: Task<Void, Never>?
  private var monitor: Task<Void, Never>?
  private var update: Task<Void, Never>?
  private var card: LocalCard?
  private var displayed: CallActivityAttributes.ContentState?
  private var dismissed = false
  private var ended = false

  public init(id: String = UUID().uuidString.lowercased(), personal: Bool = false,
    startedAt: TimeInterval, command: @escaping @MainActor (CallActivityControl) async -> Void) {
    self.id = id
    self.personal = personal
    self.start = Date(timeIntervalSince1970: startedAt)
    self.command = command
  }

  public static func personalCall(_ connected: Bool) {
    let center = ActivityCenter.shared
    center.personalConnected = connected
    if connected { center.endWaiting() }
  }

  public func observe(phase: String, participants: Int, mic: Bool, micAvailable: Bool, sharing: Bool) {
    guard !ended else { return }
    let center = ActivityCenter.shared
    if center.media !== self {
      center.media?.end()
      center.endWaiting()
      center.media = self
    }
    let version = controls.version
    controls.observe(.init(phase: phase, mic: mic, micAvailable: micAvailable, sharing: sharing))
    if version != controls.version || self.participants != participants {
      self.participants = participants
      render()
    }
  }

  // Only authenticated snapshots renew the waiting count. Track changes
  // (especially active speaker updates) are not evidence of fresh permissions.
  public func queue(_ count: Int) {
    guard !ended else { return }
    queueExpiry?.cancel()
    guard waiting != count || count > 0 else { return }
    waiting = count
    // The local timer may be suspended. ActivityKit can still expire the
    // snapshot on its own if the host can no longer confirm this count.
    queueDeadline = count > 0 ? Date().addingTimeInterval(30) : nil
    render(renew: true)
    guard count > 0 else { return }
    queueExpiry = Task { [weak self] in
      try? await Task.sleep(for: .seconds(30))
      if !Task.isCancelled { self?.queue(0) }
    }
  }

  var visible: Bool {
    guard let card else { return false }
    return card.activityState == .active || card.activityState == .stale
  }

  fileprivate func perform(_ action: String, version: Int) async {
    guard !ended, card?.activityState == .active, UIApplication.shared.isProtectedDataAvailable,
      let control = controls.begin(action, version: version) else { return }
    await command(control)
    controls.finish()
    render()
    // Completing a background intent can suspend the app immediately.
    if ended { await ActivityCenter.shared.retiring?.value }
    while let update, displayed?.version != controls.version { await update.value }
    await update?.value
  }

  func render(renew: Bool = false) {
    let center = ActivityCenter.shared
    guard !ended, !dismissed, center.media === self, let buttons = controls.controls else { return }
    guard personal ? center.personal : center.group, center.allowed else { return hide() }
    guard center.retiring == nil else { return }
    let state = CallActivityAttributes.ContentState(startedAt: start, participants: participants,
      mic: buttons.mic, micAvailable: buttons.micAvailable, sharing: buttons.sharing, phase: buttons.phase,
      waiting: buttons.phase == "connected" ? waiting : 0, version: controls.version)
    let deadline = state.waiting > 0 ? queueDeadline : Date().addingTimeInterval(180)
    let content = ActivityContent(state: state, staleDate: deadline)
    if let card {
      guard visible, update == nil, renew || displayed != state else { return }
      // Serialize updates and collapse a burst of roster changes to the latest
      // value. Controls are invalidated immediately, before the next render.
      let rosterOnly = !renew && displayed?.version == state.version && displayed?.waiting == state.waiting
      update = Task { [weak self] in
        if rosterOnly { try? await Task.sleep(for: .milliseconds(200)) }
        guard !Task.isCancelled, let self, self.card === card else { return }
        if self.controls.version == state.version && self.participants == state.participants &&
          (buttons.phase != "connected" || self.waiting == state.waiting) {
          self.displayed = state
          await card.update(content)
        }
        guard self.card === card else { return }
        self.update = nil
        self.render()
      }
      return
    }

    guard UIApplication.shared.applicationState == .active, buttons.phase != "reconnecting" else { return }
    let attributes = CallActivityAttributes(id: id, kind: personal ? "personal" : "group")
    guard let activity = try? LocalCard.request(attributes: attributes, content: content) else {
      dismissed = true
      return
    }
    card = activity
    displayed = state
    monitor = Task { [weak self] in
      for await state in activity.activityStateUpdates {
        guard let self, self.card === activity else { return }
        if state == .ended || state == .dismissed {
          self.dismissed = true
          self.hide()
          return
        }
      }
    }
    // A very quiet call may have no state transitions for minutes.
    renewal = Task { [weak self] in
      while !Task.isCancelled {
        try? await Task.sleep(for: .seconds(90))
        guard !Task.isCancelled, self?.card === activity else { return }
        self?.render(renew: true)
      }
    }
  }

  private func hide() {
    guard let card else { return }
    self.card = nil
    controls.invalidate()
    monitor?.cancel()
    renewal?.cancel()
    update?.cancel()
    update = nil
    displayed = nil
    ActivityCenter.shared.retire(card)
  }

  public func end() {
    ended = true
    queueExpiry?.cancel()
    if ActivityCenter.shared.media === self { ActivityCenter.shared.media = nil }
    hide()
  }
}
