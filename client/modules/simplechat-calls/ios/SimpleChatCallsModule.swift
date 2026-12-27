import ExpoModulesCore
import UIKit
import WebRTC

// Each mounted view is just a renderer. A change of scene, participant or
// presentation cannot start a camera or preserve a stale frame in Metal.
private final class CallVideoView: ExpoView {
  var callID = "" { didSet { bind() } }
  var local = false { didSet { bind() } }
  private var renderer: RTCMTLVideoView?
  private var track: RTCVideoTrack?
  private var screen: RemoteScreenFrames?

  required init(appContext: AppContext? = nil) {
    super.init(appContext: appContext)
    isUserInteractionEnabled = false
    clipsToBounds = true
    let center = NotificationCenter.default
    for event in [CallController.changed, UIApplication.didBecomeActiveNotification] {
      center.addObserver(self, selector: #selector(bind), name: event, object: nil)
    }
    center.addObserver(self, selector: #selector(detach), name: UIScene.willDeactivateNotification, object: nil)
  }

  override func didMoveToWindow() {
    super.didMoveToWindow()
    bind()
  }

  override func layoutSubviews() {
    super.layoutSubviews()
    if renderer == nil, !bounds.isEmpty { bind() }
  }

  @objc private func detach() {
    if let renderer {
      if let screen { screen.remove(renderer) }
      else { track?.remove(renderer) }
      renderer.removeFromSuperview()
    }
    screen = nil
    track = nil
    renderer = nil
  }

  @objc private func bind() {
    guard window != nil,
      let video = CallController.shared.videoTrack(callID: callID, local: local, view: self) else { return detach() }
    if track !== video.track || screen !== video.screen {
      detach()
      if video.screen != nil, bounds.isEmpty { return }
      let view = RTCMTLVideoView(frame: bounds)
      view.videoContentMode = local ? .scaleAspectFill : .scaleAspectFit
      view.autoresizingMask = [.flexibleWidth, .flexibleHeight]
      addSubview(view)
      track = video.track
      renderer = view
      screen = video.screen
      if let screen { screen.add(view) }
      else { track?.add(view) }
    }
    renderer?.transform = video.mirror ? CGAffineTransform(scaleX: -1, y: 1) : .identity
  }

  deinit {
    if let renderer, screen == nil { track?.remove(renderer) }
  }
}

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

    View(CallVideoView.self) {
      Prop("callId") { (view, id: String) in view.callID = id }
      Prop("local") { (view, local: Bool) in view.local = local }
    }

    AsyncFunction("prepareVideo") { (promise: Promise) in
      CallController.shared.prepareVideo { granted in promise.resolve(granted) }
    }.runOnQueue(.main)
    AsyncFunction("start") { (id: String, title: String, video: Bool) throws in
      try CallController.shared.present(id: id, title: title, caller: true, quiet: false, video: video)
    }.runOnQueue(.main)
    AsyncFunction("incoming") { (id: String, title: String, quiet: Bool, video: Bool) throws in
      try CallController.shared.present(id: id, title: title, caller: false, quiet: quiet, video: video)
    }.runOnQueue(.main)
    Function("answer") { (video: Bool) in onMain { $0.answer(video: video) } }
    Function("camera") { (enable: Bool) in onMain { $0.camera(enable) } }
    Function("flip") { onMain { $0.flip() } }
    Function("receive") { (allow: Bool, remoteRequest: String) in
      onMain { $0.receive(allow, remoteRequest: remoteRequest) }
    }
    Function("quality") { (value: String) in onMain { $0.quality(value) } }
    Function("savings") { (value: String) in onMain { $0.saveTraffic(value) } }
    Function("getSavings") { onMain { $0.savings.rawValue } }
    Function("diagnostics") { (enabled: Bool) in onMain { $0.diagnostics(enabled) } }
    Function("share") { (id: String) in onMain { $0.share(id) } }
    Function("secure") { onMain { $0.secure() } }
    Function("pip") { (enabled: Bool) in onMain { $0.pip(enabled) } }
    Function("blur") { (enabled: Bool) in onMain { $0.blur(enabled) } }
    Function("getBlur") { onMain { $0.blurred } }
    Function("getCanBlur") { CallCamera.canBlur }
    Function("end") { onMain { $0.end() } }
    Function("mute") { (muted: Bool) in onMain { $0.mute(muted) } }
    Function("speaker") { (enabled: Bool) in onMain { $0.speaker(enabled) } }
  }
}
