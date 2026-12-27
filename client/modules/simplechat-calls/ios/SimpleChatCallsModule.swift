import ExpoModulesCore
import UIKit

public final class CallsSubscriber: ExpoAppDelegateSubscriber {
  // subscriberDidRegister runs before UIApplicationMain. Create the provider
  // once UIApplication exists, still before SceneDelegate starts React.
  public func application(_ application: UIApplication,
    didFinishLaunchingWithOptions options: [UIApplication.LaunchOptionsKey: Any]? = nil) -> Bool {
    _ = CallController.shared
    return true
  }
}

private func onMain<T>(_ task: (CallController) throws -> T) rethrows -> T {
  if Thread.isMainThread { return try task(.shared) }
  return try DispatchQueue.main.sync { try task(.shared) }
}

public final class SimpleChatCallsModule: Module {
  private var observer: NSObjectProtocol?

  public func definition() -> ModuleDefinition {
    Name("SimpleChatCalls")
    Events("change")

    OnStartObserving { [weak self] in
      self?.observer = NotificationCenter.default.addObserver(forName: CallController.changed,
        object: nil, queue: .main) { [weak self] _ in
        DispatchQueue.main.async { self?.sendEvent("change", [:]) }
      }
    }
    OnStopObserving { [weak self] in
      if let observer = self?.observer { NotificationCenter.default.removeObserver(observer) }
      self?.observer = nil
    }

    AsyncFunction("bind") { (origin: String, sessionID: String) throws in
      try CallController.shared.bind(origin: origin, sessionID: sessionID)
    }.runOnQueue(.main)

    AsyncFunction("enable") { (promise: Promise) in
      CallController.shared.enable { granted in promise.resolve(granted) }
    }.runOnQueue(.main)
    AsyncFunction("disable") { () throws in
      try CallController.shared.clear(sessionID: nil, logout: false)
    }.runOnQueue(.main)

    Function("clear") { (sessionID: String?) throws in
      try onMain { try $0.clear(sessionID: sessionID) }
    }
    Function("enabled") { onMain { $0.enabled } }
    Function("registration") { onMain { $0.registration } }
    Function("endpointId") { onMain { $0.endpointID } }
    Function("snapshot") { onMain { $0.snapshot } }
    Function("error") { onMain { $0.error() } }

    AsyncFunction("start") { (id: String, title: String) throws in
      try CallController.shared.present(id: id, title: title, caller: true, quiet: false)
    }.runOnQueue(.main)
    AsyncFunction("incoming") { (id: String, title: String, quiet: Bool) throws in
      try CallController.shared.present(id: id, title: title, caller: false, quiet: quiet)
    }.runOnQueue(.main)
    Function("answer") { onMain { $0.answer() } }
    Function("end") { onMain { $0.end() } }
    Function("mute") { (muted: Bool) in onMain { $0.mute(muted) } }
    Function("speaker") { (enabled: Bool) in onMain { $0.speaker(enabled) } }
  }
}
