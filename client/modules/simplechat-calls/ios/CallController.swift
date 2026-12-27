import AVFoundation
import CallKit
import PushKit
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
    ]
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
    config.supportsVideo = false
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
      let call = prepare(id: id, binding: binding, title: generic, caller: false, quiet: false)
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

  private func update() -> CXCallUpdate {
    let info = CXCallUpdate()
    info.localizedCallerName = generic
    info.remoteHandle = CXHandle(type: .generic, value: generic)
    info.supportsHolding = false
    info.supportsGrouping = false
    info.supportsUngrouping = false
    info.supportsDTMF = false
    return info
  }

  private func report(_ call: VoiceCall, completion: @escaping () -> Void) {
    call.system = true
    provider.reportNewIncomingCall(with: call.id, update: update()) { [weak self] error in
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

  func present(id: String, title: String, caller: Bool, quiet: Bool) throws {
    guard let id = UUID(uuidString: id), let binding, enabled else { throw CallError.invalidSession }
    guard id != lastCall, id != active?.id else { return }
    guard active == nil else { throw CallError.unavailable }
    let call = prepare(id: id, binding: binding, title: title, caller: caller, quiet: quiet)
    if caller { start(call) }
    else if quiet { call.transport?.ring() }
    else { report(call) {} }
    change()
  }

  private func prepare(id: UUID, binding: CallBinding, title: String, caller: Bool, quiet: Bool) -> VoiceCall {
    let call = VoiceCall(id: id, binding: binding, title: title, caller: caller, quiet: quiet)
    active = call
    call.transport = CallTransport(binding: binding, id: id, caller: caller) { [weak self, weak call] event in
      guard let self, let call, self.active === call else { return }
      switch event {
      case .details(let chat, _):
        guard call.chat != chat else { return }
        call.chat = chat
      case .selected:
        call.phase = "connecting"
        call.pending?.fulfill()
        call.pending = nil
      case .connected:
        if call.connectedAt == nil {
          call.connectedAt = Date().timeIntervalSince1970 * 1000
          if call.caller || call.quiet {
            self.provider.reportOutgoingCall(with: call.id, connectedAt: Date())
          }
        }
        call.phase = "active"
      case .recovering: call.phase = "reconnecting"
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

  private func start(_ call: VoiceCall) {
    call.system = true
    request(CXStartCallAction(call: call.id, handle: CXHandle(type: .generic, value: generic)), for: call)
  }

  func answer() {
    guard let call = active, call.phase == "incoming" else { return }
    // A muted chat has a silent in-app invitation. Join CallKit only when
    // the recipient actually answers, without first ringing the device.
    if call.quiet { start(call) }
    else { request(CXAnswerCallAction(call: call.id), for: call) }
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
    call.transport?.answer()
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
    let rtc = RTCAudioSession.sharedInstance()
    rtc.isAudioEnabled = false
    rtc.audioSessionDidDeactivate(audioSession)
  }
}
