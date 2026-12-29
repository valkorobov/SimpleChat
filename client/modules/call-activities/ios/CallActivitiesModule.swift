import ActivityKit
import ExpoModulesCore
import UIKit

private typealias Admission = Activity<AdmissionActivityAttributes>

// Local calls and push-driven admissions have disjoint attributes and update
// paths. Finishing an old activity must not race the next request.
@MainActor final class ActivityCenter: NSObject {
  static let shared = ActivityCenter()
  var media: CallActivity?
  var personalConnected = false
  var emit: ((String, [String: String]) -> Void)?
  private(set) var group = false
  private(set) var personal = false
  private var admissions = false
  private let authorization = ActivityAuthorizationInfo()
  private var pending: Admission?
  private var starting: String?
  private var lastDismissal: String?
  private var tokenObserver: Task<Void, Never>?
  private var stateObserver: Task<Void, Never>?
  private var expiry: Task<Void, Never>?
  private(set) var retiring: Task<Void, Never>?
  private var closing = 0

  var allowed: Bool { authorization.areActivitiesEnabled }

  private override init() {
    super.init()
    // Media sessions cannot survive a process restart. A pending request can:
    // JS revalidates the original endpoint and seat against its secure binding.
    for activity in Activity<CallActivityAttributes>.activities { retire(activity) }
    for activity in Admission.activities {
      if pending == nil, activity.activityState == .active || activity.activityState == .stale,
        activity.content.state.retainUntil > Date().timeIntervalSince1970 {
        observe(activity)
      } else {
        retire(activity)
      }
    }
    NotificationCenter.default.addObserver(self, selector: #selector(foreground),
      name: UIApplication.didBecomeActiveNotification, object: nil)
    Task {
      for await enabled in authorization.activityEnablementUpdates {
        if !enabled { endWaiting() }
        media?.render()
      }
    }
  }

  @objc private func foreground() {
    media?.render(renew: true)
    if !allowed { endWaiting() }
  }

  func configure(group: Bool, personal: Bool, admissions: Bool) -> Bool {
    self.group = group
    self.personal = personal
    self.admissions = admissions
    if !admissions || !allowed { endWaiting() }
    media?.render()
    return allowed
  }

  func retire<A: Sendable>(_ activity: Activity<A>) {
    closing += 1
    retiring = Task { [previous = retiring] in
      await previous?.value
      await activity.end(nil, dismissalPolicy: .immediate)
      closing -= 1
      if closing == 0 {
        retiring = nil
        media?.render()
      }
    }
  }

  func current() -> [String: String]? {
    if let media, media.visible {
      return ["binding": media.id, "kind": media.personal ? "personal" : "group"]
    }
    guard let pending, pending.activityState == .active || pending.activityState == .stale else { return nil }
    return ["binding": pending.attributes.id, "kind": "admission"]
  }

  func token(_ id: String) -> [String: String]? {
    guard admissions, pending?.attributes.id == id, let data = pending?.pushToken else { return nil }
    return ["binding": id, "token": hex(data)]
  }

  private func hex(_ data: Data) -> String {
    data.map { String(format: "%02x", $0) }.joined()
  }

  func waiting(_ id: String, approved: Bool, expiresAt: Int) async -> Bool {
    guard admissions, allowed, media == nil, !personalConnected,
      UUID(uuidString: id) != nil, lastDismissal != id else { return false }
    let status = approved ? "approved" : "waiting"
    let state = AdmissionActivityAttributes.ContentState(status: status, expiresAt: expiresAt)
    let content = ActivityContent(state: state, staleDate: Date(timeIntervalSince1970: Double(expiresAt)))
    if let pending, pending.attributes.id == id {
      // A server push can beat a lobby refresh. Never downgrade an approval.
      if approved && pending.content.state.status == "waiting" { await pending.update(content) }
      return self.pending === pending
    }
    if pending != nil { endWaiting() }
    starting = id
    await retiring?.value
    guard starting == id else { return false }
    starting = nil
    guard admissions, allowed, media == nil, !personalConnected, pending == nil,
      UIApplication.shared.applicationState == .active, expiresAt > Int(Date().timeIntervalSince1970),
      let activity = try? Admission.request(attributes: .init(id: id), content: content, pushType: .token)
      else { return false }
    observe(activity)
    return true
  }

  private func observe(_ activity: Admission) {
    pending = activity
    let id = activity.attributes.id
    tokenObserver = Task {
      for await value in activity.pushTokenUpdates {
        guard pending === activity else { return }
        if admissions { emit?("token", ["binding": id, "token": hex(value)]) }
      }
    }
    stateObserver = Task {
      for await state in activity.activityStateUpdates {
        guard pending === activity else { return }
        if state == .stale, activity.content.state.status == "approved",
          activity.content.state.expiresAt <= Int(Date().timeIntervalSince1970) {
          endWaiting(id)
          return
        }
        if state == .dismissed || state == .ended {
          lastDismissal = id
          endWaiting(id)
          return
        }
      }
    }
    expiry = Task {
      while pending === activity {
        let remaining = activity.content.state.retainUntil - Date().timeIntervalSince1970
        guard remaining > 0 else { endWaiting(id); return }
        try? await Task.sleep(for: .seconds(remaining))
        if Task.isCancelled { return }
      }
    }
  }

  func endWaiting(_ id: String? = nil) {
    if id == nil || id == starting { starting = nil }
    guard let pending, id == nil || pending.attributes.id == id else { return }
    self.pending = nil
    tokenObserver?.cancel()
    stateObserver?.cancel()
    expiry?.cancel()
    retire(pending)
    emit?("dismissed", ["binding": pending.attributes.id])
  }

  func clear() {
    group = false
    personal = false
    admissions = false
    media?.end()
    endWaiting()
  }
}

public final class CallActivitiesModule: Module {
  public func definition() -> ModuleDefinition {
    Name("SimpleChatCallActivities")
    Events("token", "dismissed")

    AsyncFunction("configure") { [weak self] (group: Bool, personal: Bool, admission: Bool) -> Bool in
      MainActor.assumeIsolated {
        let center = ActivityCenter.shared
        center.emit = { [weak self] name, data in self?.sendEvent(name, data) }
        return center.configure(group: group, personal: personal, admissions: admission)
      }
    }.runOnQueue(.main)
    AsyncFunction("waiting") { (id: String, approved: Bool, expiresAt: Int) async -> Bool in
      await ActivityCenter.shared.waiting(id, approved: approved, expiresAt: expiresAt)
    }
    AsyncFunction("token") { (id: String) async -> [String: String]? in
      await ActivityCenter.shared.token(id)
    }
    AsyncFunction("current") { () async -> [String: String]? in
      await ActivityCenter.shared.current()
    }
    Function("endWaiting") { (id: String) in
      Task { @MainActor in ActivityCenter.shared.endWaiting(id) }
    }
    Function("clear") {
      Task { @MainActor in ActivityCenter.shared.clear() }
    }
  }
}
