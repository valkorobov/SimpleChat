import AVFoundation
import CallKit
import Network
import PushKit
import SimpleChatCallActivities
import UIKit
import WebRTC

private final class VoiceCall {
  let id: UUID
  let binding: CallBinding
  let caller: Bool
  var title: String
  var quiet: Bool
  var phase: String
  var chat: UUID?
  var connectedAt: Double?
  var muted = false
  var speaker = false
  var system = false
  var pending: CXCallAction?
  var transport: CallTransport?
  var requestedVideo = false
  var videoAction: UUID?
  var reportedVideo = false
  let path = NWPathMonitor()
  var picture: CallPiP?
  var screenActivity: (request: String, card: CallActivity)?
  weak var remoteView: UIView?
  var canPip: Bool {
    CallPiP.available && video.source != .screen && video.remoteSource == .camera
      && video.remoteCamera == "on" && video.remoteTrack != nil
  }
  func refreshSavings() {
    let route = path.currentPath
    let mode = CallController.shared.savings
    video.saveTraffic(mode.active(cellular: route.usesInterfaceType(.cellular),
      expensive: route.isExpensive, constrained: route.isConstrained))
  }
  lazy var video = CallVideo { [weak self] in
    if let self { CallController.shared.videoChanged(self) }
  }

  init(id: UUID, binding: CallBinding, title: String, caller: Bool, quiet: Bool) {
    self.id = id
    self.binding = binding
    self.title = title
    self.caller = caller
    self.quiet = quiet
    self.phase = caller ? "ringing" : "incoming"
  }

  var snapshot: [String: Any] {
    var value: [String: Any] = [
      "callId": id.wire, "sessionId": binding.session.wire, "title": title, "quiet": quiet,
      "phase": phase, "muted": muted, "speaker": speaker, "connectedAt": connectedAt as Any,
      "requestedVideo": requestedVideo, "videoEnabled": video.enabled,
      "camera": video.camera, "remoteCamera": video.remoteCamera, "front": video.input?.front ?? true,
      "source": video.source.rawValue, "remoteSource": video.remoteSource.rawValue,
      "screenReady": video.screenReady, "mediaV2": video.mediaV2,
      "canShare": video.canShare && ScreenShare.available,
      "canPip": canPip,
      "pipActive": picture?.active == true,
      "canBlur": CallCamera.canBlur, "blurred": CallController.shared.blurred,
      "savings": CallController.shared.savings.rawValue, "saving": video.quality.saving,
      "quality": video.quality.manual.rawValue, "qualityReason": video.quality.reason,
    ]
    if let request = video.remoteRequest { value["remoteRequest"] = request }
    if let request = video.screenRequest { value["screenRequest"] = request }
    if video.diagnostics { value["stats"] = video.stats }
    if let notice = video.notice { value["videoNotice"] = notice }
    if let chat { value["chatId"] = chat.wire }
    return value
  }
}

// The app delegate owns calls even if React never mounts (a locked iPhone).
// PushKit, CallKit, Expo commands and CallTransport all enter on the main queue.
final class CallController: NSObject, CXProviderDelegate, PKPushRegistryDelegate {
  static let shared = CallController()
  static let changed = Notification.Name("SimpleChat.VoiceChanged")
  private let provider: CXProvider
  private let system = CXCallController(queue: .main)
  private let pushes = PKPushRegistry(queue: .main)
  private let audio = AVAudioSession.sharedInstance()
  private var account: (origin: String, session: UUID)?
  private var binding: CallBinding?
  private var active: VoiceCall?
  private var cameraRequest: (id: UUID, complete: (Bool) -> Void)?
  private var cameraResult: Bool?
  private var preparedVideo = false
  private enum PushToken { case pending, valid(String), invalidated }
  private var token: PushToken = .pending
  private var notice: String?
  private var lastCall: UUID?
  private let generic = "Вызов SimpleChat"

  private override init() {
    let config = CXProviderConfiguration()
    config.maximumCallGroups = 1
    config.maximumCallsPerCallGroup = 1
    config.supportedHandleTypes = [.generic]
    config.includesCallsInRecents = false
    config.supportsVideo = true
    provider = CXProvider(configuration: config)
    super.init()
    provider.setDelegate(self, queue: .main)
    pushes.delegate = self
    binding = try? CallBinding.load()
    if binding != nil || !UIApplication.shared.isProtectedDataAvailable {
      pushes.desiredPushTypes = [.voIP]
    }
    NotificationCenter.default.addObserver(self, selector: #selector(routeChanged), name:
      AVAudioSession.routeChangeNotification, object: audio)
    NotificationCenter.default.addObserver(self, selector: #selector(activated), name:
      UIApplication.didBecomeActiveNotification, object: nil)
    NotificationCenter.default.addObserver(self, selector: #selector(stopCapture), name:
      UIScene.willDeactivateNotification, object: nil)
    NotificationCenter.default.addObserver(self, selector: #selector(background), name:
      UIScene.didEnterBackgroundNotification, object: nil)
    for event in [UIApplication.protectedDataWillBecomeUnavailableNotification, UIScene.didDisconnectNotification] {
      NotificationCenter.default.addObserver(self, selector: #selector(locked), name: event, object: nil)
    }
  }

  var snapshot: [String: Any]? { active?.snapshot }
  var endpointID: String? { enabled ? binding?.endpoint.wire : nil }
  var registration: [String: Any]? {
    guard enabled, let binding else { return nil }
    var value: [String: Any] = ["device_secret": binding.secret]
    switch token {
    case .pending:
      // On cold launch leave the server's existing token in place until
      // PushKit supplies credentials or explicitly invalidates them.
      if let current = pushes.pushToken(for: .voIP) { value["token"] = current.hex }
    case .valid(let current): value["token"] = current
    case .invalidated: value["token"] = NSNull()
    }
    return value
  }

  var enabled: Bool {
    guard let binding, let account else { return false }
    return binding.session == account.session && binding.origin == account.origin && hasPermission
  }

  private var hasPermission: Bool {
    if #available(iOS 17, *) { return AVAudioApplication.shared.recordPermission == .granted }
    return audio.recordPermission == .granted
  }

  private func change() { NotificationCenter.default.post(name: Self.changed, object: nil) }

  func error() -> String? {
    defer { notice = nil }
    return notice
  }

  func bind(origin: String, sessionID: String) throws {
    guard let id = UUID(uuidString: sessionID), CallBinding.valid(origin) else { throw CallError.invalidSession }
    if binding == nil { binding = try CallBinding.load() }
    if let binding, binding.origin != origin || binding.session != id {
      try clear(sessionID: nil)
    }
    account = (origin, id)
    if enabled { pushes.desiredPushTypes = [.voIP] }
  }

  func enable(_ complete: @escaping (Bool) -> Void) {
    guard let owner = account else { return complete(false) }
    let allowed: (Bool) -> Void = { [weak self] granted in
      DispatchQueue.main.async {
        guard let self, granted, self.account?.session == owner.session, self.account?.origin == owner.origin else {
          return complete(false)
        }
        do {
          if self.binding == nil {
            let item = try CallBinding.create(origin: owner.origin, session: owner.session)
            try item.save()
            self.binding = item
          }
          self.pushes.desiredPushTypes = [.voIP]
          complete(true)
          self.change()
        } catch {
          self.notice = "Не удалось сохранить настройки звонков."
          complete(false)
          self.change()
        }
      }
    }
    if #available(iOS 17, *) { AVAudioApplication.requestRecordPermission(completionHandler: allowed) }
    else { audio.requestRecordPermission(allowed) }
  }

  func clear(sessionID: String?, logout: Bool = true) throws {
    if let sessionID, UUID(uuidString: sessionID) != (binding?.session ?? account?.session) { return }
    if let active { finish(active, .remoteEnded, notify: true) }
    completeCamera(false)
    preparedVideo = false
    if logout { account = nil }
    binding = nil
    token = .pending
    notice = nil
    pushes.desiredPushTypes = []
    try CallBinding.erase()
    change()
  }

  @objc private func activated() {
    if !hasPermission, binding != nil {
      try? clear(sessionID: nil, logout: false)
    }
    if let cameraResult { completeCamera(cameraResult) }
    if AVCaptureDevice.authorizationStatus(for: .video) != .authorized { stopCapture() }
  }

  private var foreground: Bool {
    let app = UIApplication.shared
    return enabled && app.isProtectedDataAvailable && app.applicationState == .active
      && app.connectedScenes.contains { $0.activationState == .foregroundActive }
  }

  @objc private func stopCapture() {
    active?.videoAction = nil
    // A selected screen can outlive a scene switch. A camera never can.
    if active?.video.source == .camera { active?.video.stopCamera() }
  }

  @objc private func background() {
    stopCapture()
    completeCamera(false)
    preparedVideo = false
    if active?.video.remoteCamera == "requested" { active?.video.decide(false) }
  }

  @objc private func locked() {
    background()
    secure()
  }

  func secure() {
    guard let call = active else { return }
    call.video.stopScreen()
    if call.video.remoteSource == .screen { call.video.decide(false) }
    call.picture?.stop()
  }

  // The permission dialog can temporarily deactivate the scene. Complete only
  // after reactivation and discard the result on lock, background, or hangup.
  private func completeCamera(_ granted: Bool) {
    guard let request = cameraRequest else { return }
    cameraRequest = nil
    cameraResult = nil
    request.complete(granted && foreground)
  }

  private func cameraAccess(_ complete: @escaping (Bool) -> Void) {
    guard foreground, cameraRequest == nil, CallCamera.available else { return complete(false) }
    switch AVCaptureDevice.authorizationStatus(for: .video) {
    case .authorized: complete(true)
    case .notDetermined:
      let id = UUID()
      cameraRequest = (id, complete)
      AVCaptureDevice.requestAccess(for: .video) { [weak self] granted in
        DispatchQueue.main.async { [weak self] in
          guard let self, self.cameraRequest?.id == id else { return }
          if UIApplication.shared.applicationState == .inactive { self.cameraResult = granted }
          else { self.completeCamera(granted) }
        }
      }
    default: complete(false)
    }
  }

  // The HTTP invitation occurs between prepareVideo and present. A lock or
  // account switch in that interval invalidates the outgoing camera choice.
  func prepareVideo(_ complete: @escaping (Bool) -> Void) {
    preparedVideo = false
    guard active == nil else { return complete(false) }
    cameraAccess { [weak self] allowed in
      guard let self, self.active == nil else { return complete(false) }
      self.preparedVideo = allowed
      complete(allowed)
    }
  }

  private func capture(_ call: VoiceCall) {
    guard active === call, foreground, cameraRequest == nil, call.video.source == .none else { return }
    let epoch = call.video.permissionEpoch
    cameraAccess { [weak self, weak call] allowed in
      guard let self, let call, self.active === call,
        self.foreground, call.video.permissionEpoch == epoch else { return }
      guard allowed else {
        return call.video.message("Проверьте доступ к камере в настройках iOS.")
      }
      guard !self.blurred || CallCamera.canBlur else {
        return call.video.message("Размытие недоступно. Чтобы включить камеру без эффекта, отключите его.")
      }
      let camera = CallCamera(blur: self.blurred) { [weak call] camera, error in
        guard let call, call.video.input === camera else { return }
        if let error { call.video.stopCamera(error) }
        else { call.video.cameraChanged(camera) }
      }
      guard camera.start(front: true) else { return call.video.message("Камера недоступна.") }
      call.video.setInput(camera)
    }
  }

  func camera(_ enable: Bool) {
    guard let call = active else { return }
    if !enable { call.video.stopCamera() }
    else if call.video.enabled && call.phase == "active" { capture(call) }
  }

  func flip() {
    guard foreground, let call = active, let camera = call.video.input as? CallCamera else { return }
    if !camera.start(front: !camera.front) { call.video.message("Другая камера недоступна.") }
  }

  func receive(_ allow: Bool, remoteRequest: String) {
    guard foreground else { return }
    active?.video.decide(allow, remoteRequest: remoteRequest)
  }

  var savings: VideoSavings {
    VideoSavings(rawValue: UserDefaults.standard.string(forKey: "Calls.savings") ?? "") ?? .off
  }

  var blurred: Bool { UserDefaults.standard.bool(forKey: "Calls.blur") }

  func saveTraffic(_ mode: String) {
    guard let value = VideoSavings(rawValue: mode) else { return }
    UserDefaults.standard.set(value.rawValue, forKey: "Calls.savings")
    active?.refreshSavings()
    change()
  }

  func blur(_ enabled: Bool) {
    guard !enabled || CallCamera.canBlur else { return }
    UserDefaults.standard.set(enabled, forKey: "Calls.blur")
    (active?.video.input as? CallCamera)?.setBlur(enabled)
    change()
  }

  func quality(_ mode: String) {
    if let limit = VideoLimit(rawValue: mode) { active?.video.limit(limit) }
  }

  func diagnostics(_ enabled: Bool) {
    active?.video.diagnostics = enabled
    change()
  }

  func share(_ id: String) {
    guard foreground, let call = active, call.phase == "active", ScreenShare.available else { return }
    let video = call.video
    if video.source != .screen {
      guard id.isEmpty else { return }
      call.picture?.stop()
      return video.requestScreen()
    }
    guard video.screenReady, id == video.screenRequest else { return }
    let screen = ScreenShare { [weak video] error in
      guard video?.screenRequest == id else { return }
      video?.stopScreen(error)
    }
    guard video.beginPicker(screen) else { return }
    // Choosing another app may immediately background SimpleChat. Request the
    // projection while foregrounded and only after consent and a second tap.
    MainActor.assumeIsolated {
      let card = CallActivity(personal: true, startedAt: Date().timeIntervalSince1970) {
        [weak self, weak call] action in
        guard action == .stopScreen, let self, let call, self.active === call,
          call.video.screenRequest == id, call.video.sending else { return }
        call.video.stopScreen()
      }
      call.screenActivity = (id, card)
      card.observe(phase: "picking", participants: 2, mic: false, micAvailable: false, sharing: false)
    }
    screen.start { [weak self, weak call, weak screen] ready in
      guard let screen else { return }
      guard let self, let call, self.active === call, call.video.screenRequest == id else { return screen.stop() }
      guard UIApplication.shared.isProtectedDataAvailable else { return call.video.stopScreen() }
      // The selected application may already be in the foreground.
      call.video.picked(screen, success: ready)
    }
  }

  func pip(_ enabled: Bool) {
    guard let call = active else { return }
    guard enabled else { call.picture?.stop(); return }
    guard foreground, call.canPip,
      let track = call.video.remoteTrack, let view = call.remoteView, view.window != nil else { return }
    if call.picture == nil {
      call.picture = CallPiP { [weak self] in self?.change() }
    }
    call.picture?.start(track: track, view: view)
  }

  func videoTrack(callID: String, local: Bool, view: UIView)
    -> (track: RTCVideoTrack, mirror: Bool, screen: RemoteScreenFrames?)? {
    guard let call = active, call.id.wire == callID, foreground,
      let track = local ? call.video.localTrack : call.video.remoteTrack else { return nil }
    if !local { call.remoteView = view }
    return (track, local && call.video.input?.front == true, local ? nil : call.video.remoteScreen)
  }

  fileprivate func videoChanged(_ call: VoiceCall) {
    guard active === call else { return }
    if let activity = call.screenActivity {
      MainActor.assumeIsolated {
        if call.video.screenRequest != activity.request {
          activity.card.end()
          call.screenActivity = nil
        } else if call.video.sending {
          activity.card.observe(phase: call.video.quality.paused ? "paused" : "connected",
            participants: 2, mic: false, micAvailable: false, sharing: true)
        }
      }
    }
    if !call.canPip {
      call.picture?.stop()
      call.remoteView = nil
    }
    let invitation = call.phase == "incoming" || call.phase == "ringing"
    let video = invitation ? call.requestedVideo : (call.video.input != nil || call.video.remoteTrack != nil)
    if call.system, video != call.reportedVideo {
      call.reportedVideo = video
      provider.reportCall(with: call.id, updated: update(video: video))
    }
    change()
  }

  func pushRegistry(_ registry: PKPushRegistry, didUpdate credentials: PKPushCredentials, for type: PKPushType) {
    guard type == .voIP else { return }
    token = .valid(credentials.token.hex)
    change()
  }

  func pushRegistry(_ registry: PKPushRegistry, didInvalidatePushTokenFor type: PKPushType) {
    guard type == .voIP else { return }
    token = .invalidated
    change()
  }

  func pushRegistry(_ registry: PKPushRegistry, didReceiveIncomingPushWith payload: PKPushPayload,
    for type: PKPushType, completion: @escaping () -> Void) {
    guard type == .voIP else { return completion() }
    push(payload, required: true, completion: completion)
  }

  #if compiler(>=6.3)
  @available(iOS 26.4, *)
  func pushRegistry(_ registry: PKPushRegistry, didReceiveIncomingVoIPPushWith payload: PKPushPayload,
    metadata: PKVoIPPushMetadata, withCompletionHandler completion: @escaping () -> Void) {
    push(payload, required: metadata.mustReport, completion: completion)
  }
  #endif

  private func push(_ payload: PKPushPayload, required: Bool, completion: @escaping () -> Void) {
    let id = (payload.dictionaryPayload["call_id"] as? String).flatMap(UUID.init(uuidString:))
    let expired = CallInvitation.expired(payload.dictionaryPayload["expires_at"] as? String)
    if !expired, binding == nil { binding = try? CallBinding.load() }
    if !expired, let id, let binding, active == nil, id != lastCall, hasPermission {
      let video = payload.dictionaryPayload["requested_media"] as? String == "video"
      let call = prepare(id: id, binding: binding, title: generic, caller: false, quiet: false, video: video)
      report(call, completion: completion)
      return
    }
    guard required else { return completion() }
    // Even a stale push may require a report. A duplicate uses the same UUID,
    // leaving the existing CallKit call and its media untouched.
    let uuid = id ?? UUID()
    let duplicate = active?.id == uuid
    provider.reportNewIncomingCall(with: uuid, update: update()) { [weak self] error in
      if !duplicate && error == nil {
        self?.provider.reportCall(with: uuid, endedAt: Date(), reason: .failed)
      }
      completion()
    }
  }

  private func update(video: Bool = false) -> CXCallUpdate {
    let info = CXCallUpdate()
    info.localizedCallerName = generic
    info.remoteHandle = CXHandle(type: .generic, value: generic)
    info.supportsHolding = false
    info.supportsGrouping = false
    info.supportsUngrouping = false
    info.supportsDTMF = false
    info.hasVideo = video
    return info
  }

  private func report(_ call: VoiceCall, completion: @escaping () -> Void) {
    call.system = true
    call.reportedVideo = call.requestedVideo
    provider.reportNewIncomingCall(with: call.id, update: update(video: call.requestedVideo)) { [weak self] error in
      DispatchQueue.main.async {
        defer { completion() }
        guard let self else { return }
        if error != nil { self.finish(call, .failed, notify: false, report: false) }
        else if self.active !== call { self.provider.reportCall(with: call.id, endedAt: Date(), reason: .remoteEnded) }
      }
    }
    call.transport?.ring()
    change()
  }

  func present(id: String, title: String, caller: Bool, quiet: Bool, video: Bool) throws {
    guard let id = UUID(uuidString: id), let binding, enabled else { throw CallError.invalidSession }
    guard id != lastCall, id != active?.id else { return }
    guard active == nil else { throw CallError.unavailable }
    if caller, video, !foreground || !preparedVideo { throw CallError.unavailable }
    let call = prepare(id: id, binding: binding, title: title, caller: caller, quiet: quiet, video: video)
    if caller {
      if video { capture(call) }
      start(call, video: video)
    }
    else if quiet { call.transport?.ring() }
    else { report(call) {} }
    change()
  }

  private func prepare(id: UUID, binding: CallBinding, title: String, caller: Bool, quiet: Bool,
    video: Bool) -> VoiceCall {
    preparedVideo = false
    NotificationCenter.default.post(name: Notification.Name("SimpleChatCallWillStart"), object: nil)
    let call = VoiceCall(id: id, binding: binding, title: title, caller: caller, quiet: quiet)
    call.requestedVideo = video
    active = call
    call.refreshSavings()
    call.path.pathUpdateHandler = { [weak call] _ in call?.refreshSavings() }
    call.path.start(queue: .main)
    call.transport = CallTransport(binding: binding, id: id, caller: caller,
      video: call.video) { [weak self, weak call] event in
      guard let self, let call, self.active === call else { return }
      switch event {
      case .details(let chat, let video):
        guard call.chat != chat || call.requestedVideo != video else { return }
        call.chat = chat
        call.requestedVideo = video
        return self.videoChanged(call)
      case .selected(let video):
        call.phase = "connecting"
        call.pending?.fulfill()
        call.pending = nil
        if video, !call.caller, call.videoAction != nil { self.capture(call) }
        call.videoAction = nil
        return self.videoChanged(call)
      case .connected:
        if call.connectedAt == nil {
          MainActor.assumeIsolated { CallActivity.personalCall(true) }
          call.connectedAt = Date().timeIntervalSince1970 * 1000
          if call.caller || call.quiet {
            self.provider.reportOutgoingCall(with: call.id, connectedAt: Date())
          }
        }
        call.phase = "active"
      case .recovering:
        // A brief ICE outage can heal without a new signaling generation.
        // The screen must still require another explicit invitation.
        self.secure()
        call.phase = "reconnecting"
      case .answeredElsewhere: return self.finish(call, .answeredElsewhere, notify: false)
      case .ended: return self.finish(call, .remoteEnded, notify: false)
      case .failed: return self.finish(call, .failed, notify: true)
      }
      self.change()
    }
    return call
  }

  private func request(_ action: CXCallAction, for call: VoiceCall) {
    system.request(CXTransaction(action: action)) { [weak self] error in
      guard error != nil else { return }
      DispatchQueue.main.async {
        if action is CXSetMutedCallAction { return }
        self?.finish(call, .failed, notify: true)
      }
    }
  }

  private func start(_ call: VoiceCall, video: Bool) {
    call.system = true
    let action = CXStartCallAction(call: call.id, handle: CXHandle(type: .generic, value: generic))
    action.isVideo = video
    call.reportedVideo = video
    if video && !call.caller { call.videoAction = action.uuid }
    request(action, for: call)
  }

  func answer(video: Bool) {
    guard let call = active, call.phase == "incoming" else { return }
    let withCamera = video && call.requestedVideo && foreground
    // A muted chat has a silent in-app invitation. Join CallKit only when
    // the recipient actually answers, without first ringing the device.
    if call.quiet { start(call, video: withCamera) }
    else {
      let action = CXAnswerCallAction(call: call.id)
      call.videoAction = withCamera ? action.uuid : nil
      request(action, for: call)
    }
  }

  func end() {
    guard let call = active else { return }
    if call.system { request(CXEndCallAction(call: call.id), for: call) }
    else { finish(call, .remoteEnded, notify: true) }
  }

  func mute(_ muted: Bool) {
    guard let call = active, call.system else { return }
    request(CXSetMutedCallAction(call: call.id, muted: muted), for: call)
  }

  func speaker(_ enabled: Bool) {
    guard active != nil else { return }
    do {
      try audio.overrideOutputAudioPort(enabled ? .speaker : .none)
      routeChanged()
    } catch {
      notice = "Не удалось переключить динамик."
      change()
    }
  }

  @objc private func routeChanged() {
    DispatchQueue.main.async { [weak self] in
      guard let self, let call = self.active else { return }
      call.speaker = self.audio.currentRoute.outputs.contains { $0.portType == .builtInSpeaker }
      self.change()
    }
  }

  private func finish(_ call: VoiceCall, _ reason: CXCallEndedReason, notify: Bool, report: Bool = true) {
    guard active === call else { return }
    active = nil
    MainActor.assumeIsolated {
      call.screenActivity?.card.end()
      CallActivity.personalCall(false)
    }
    call.path.cancel()
    call.picture?.stop()
    completeCamera(false)
    lastCall = call.id
    call.pending?.fail()
    call.pending = nil
    call.transport?.close(notify: notify)
    if report && call.system { provider.reportCall(with: call.id, endedAt: Date(), reason: reason) }
    if reason == .failed { notice = "Не удалось соединиться. Попробуйте ещё раз." }
    change()
  }

  func providerDidReset(_ provider: CXProvider) {
    if let call = active { finish(call, .failed, notify: true, report: false) }
    RTCAudioSession.sharedInstance().isAudioEnabled = false
  }

  private func configure(_ action: CXCallAction) -> VoiceCall? {
    guard let call = active, call.id == action.callUUID else { action.fail(); return nil }
    do {
      guard hasPermission else { throw CallError.unavailable }
      RTCAudioSession.sharedInstance().useManualAudio = true
      RTCAudioSession.sharedInstance().isAudioEnabled = false
      try audio.setCategory(.playAndRecord, mode: .voiceChat, options: [.allowBluetoothHFP])
      return call
    } catch {
      action.fail()
      finish(call, .failed, notify: true)
      return nil
    }
  }

  func provider(_ provider: CXProvider, perform action: CXStartCallAction) {
    guard let call = configure(action) else { return }
    provider.reportOutgoingCall(with: call.id, startedConnectingAt: Date())
    if call.caller {
      action.fulfill()
      call.transport?.ring()
    } else {
      accept(call, action: action)
    }
  }

  func provider(_ provider: CXProvider, perform action: CXAnswerCallAction) {
    guard let call = configure(action) else { return }
    accept(call, action: action)
  }

  private func accept(_ call: VoiceCall, action: CXCallAction) {
    guard call.pending == nil, call.phase == "incoming" else { return action.fail() }
    call.pending = action
    call.phase = "connecting"
    // System and headset actions never inherit a concurrent in-app choice.
    let video = call.videoAction == action.uuid && foreground
    if !video { call.videoAction = nil }
    call.transport?.answer(video: video)
    change()
  }

  func provider(_ provider: CXProvider, timedOutPerforming action: CXAction) {
    guard let action = action as? CXCallAction, let call = active, call.id == action.callUUID else { return }
    call.pending = nil
    finish(call, .failed, notify: true)
  }

  func provider(_ provider: CXProvider, perform action: CXEndCallAction) {
    guard let call = active, call.id == action.callUUID else { return action.fail() }
    finish(call, .remoteEnded, notify: true, report: false)
    action.fulfill()
  }

  func provider(_ provider: CXProvider, perform action: CXSetMutedCallAction) {
    guard let call = active, call.id == action.callUUID else { return action.fail() }
    call.muted = action.isMuted
    call.transport?.mute(action.isMuted)
    action.fulfill()
    change()
  }

  func provider(_ provider: CXProvider, didActivate audioSession: AVAudioSession) {
    let rtc = RTCAudioSession.sharedInstance()
    rtc.audioSessionDidActivate(audioSession)
    rtc.isAudioEnabled = true
    routeChanged()
  }

  func provider(_ provider: CXProvider, didDeactivate audioSession: AVAudioSession) {
    stopCapture()
    let rtc = RTCAudioSession.sharedInstance()
    rtc.isAudioEnabled = false
    rtc.audioSessionDidDeactivate(audioSession)
  }
}
