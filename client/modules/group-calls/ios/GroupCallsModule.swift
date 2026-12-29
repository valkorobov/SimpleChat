import AVFoundation
import AVKit
import Combine
import ExpoModulesCore
import LiveKit
import LiveKitWebRTC
import SimpleChatCallActivities
#if canImport(ScreenCaptureKit)
import ScreenCaptureKit
#endif

private enum GroupMediaError: Error { case unavailable }

private enum GroupVideoQuality {
  static let maxFPS = 120
  static let maxBitrate = 50_000_000
  static let maxSize = Dimensions.h2160_169
  static let preview = CameraCaptureOptions(position: .front, dimensions: .h540_169, fps: 24)

  // LiveKit applies a bitrate cap to each encoding. Reserve both smaller
  // layers inside the same budget as the main layer, matching the Web client.
  static let publishing: VideoPublishOptions = {
    let layers = [
      VideoParameters(dimensions: .h180_169, encoding: VideoEncoding(maxBitrate: 150_000, maxFps: 15)),
      VideoParameters(dimensions: .h360_169, encoding: VideoEncoding(maxBitrate: 600_000, maxFps: 30)),
    ]
    let remaining = layers.reduce(maxBitrate) { $0 - $1.encoding.maxBitrate }
    let main = VideoEncoding(maxBitrate: remaining, maxFps: maxFPS)
    return VideoPublishOptions(encoding: main, screenShareEncoding: main, simulcast: true,
      simulcastLayers: layers, screenShareSimulcastLayers: layers)
  }()

  static func camera(position: AVCaptureDevice.Position, allowFallback: Bool) async throws -> CameraCaptureOptions {
    let devices = try await CameraCapturer.captureDevices()
    guard let device = devices.first(where: { $0.position == position && $0.deviceType == .builtInWideAngleCamera })
      ?? devices.first(where: { $0.position == position }) ?? (allowFallback ? devices.first : nil)
      else { throw GroupMediaError.unavailable }

    // LiveKit's automatic selection prefers a frame-rate match, which could
    // select 720p120 over 4K60. Use the actual WebRTC formats of this lens.
    var best: CameraCaptureOptions?
    var score = (0, Int32(0), 0)
    for format in LKRTCCameraVideoCapturer.supportedFormats(for: device) {
      let size = CMVideoFormatDescriptionGetDimensions(format.formatDescription)
      guard max(size.width, size.height) <= maxSize.width,
        min(size.width, size.height) <= maxSize.height else { continue }
      for range in format.videoSupportedFrameRateRanges {
        let fps = min(maxFPS, Int(range.maxFrameRate))
        guard fps > 0, Double(fps) >= range.minFrameRate else { continue }
        let rank = (fps >= 24 ? 1 : 0, size.width * size.height, fps)
        if rank > score {
          score = rank
          best = CameraCaptureOptions(device: device, position: device.position,
            preferredFormat: format, dimensions: Dimensions(from: size), fps: fps)
        }
      }
    }
    return best ?? CameraCaptureOptions(device: device, position: device.position, dimensions: .h720_169, fps: 30)
  }

  @MainActor static func screen() -> ScreenShareCaptureOptions {
    // ScreenCaptureKit picks the actual frame rate. The encoder still caps
    // publication at maxFPS. Avoid requesting a 4K buffer for a smaller display.
    let screen = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }
      .first { $0.activationState == .foregroundActive && $0.keyWindow != nil }?.screen
    var size = maxSize
    if let screen {
      let pixels = screen.nativeBounds.size
      let long = max(pixels.width, pixels.height), short = min(pixels.width, pixels.height)
      let scale = min(1, CGFloat(maxSize.width) / long, CGFloat(maxSize.height) / short)
      let w = Int32(long * scale) & ~1, h = Int32(short * scale) & ~1
      let landscape = screen.bounds.width > screen.bounds.height
      size = Dimensions(width: landscape ? w : h, height: landscape ? h : w)
    }
    return ScreenShareCaptureOptions(dimensions: size, fps: maxFPS,
      appAudio: false, useBroadcastExtension: false, useScreenCaptureKit: true)
  }
}

private extension Participant {
  var key: String { identity?.stringValue ?? "" }
  func publication(_ source: Track.Source) -> TrackPublication? {
    trackPublications.values.first { $0.source == source }
  }

  var qualityLabel: String {
    switch connectionQuality {
    case .lost: return "lost"
    case .poor: return "poor"
    case .good: return "good"
    case .excellent: return "excellent"
    default: return "unknown"
    }
  }
}

private final class GroupVideoView: ExpoView {
  let onFailure = EventDispatcher()
  var identity = "" { didSet { bind() } }
  var screen = false { didSet { bind() } }
  var preview = false { didSet { bind() } }
  private let video = VideoView(frame: .zero)
  private var camera: LocalVideoTrack?
  private var opening: Task<Void, Never>?

  required init(appContext: AppContext? = nil) {
    super.init(appContext: appContext)
    video.autoresizingMask = [.flexibleWidth, .flexibleHeight]
    video.frame = bounds
    addSubview(video)
    clipsToBounds = true
    NotificationCenter.default.addObserver(self, selector: #selector(bind),
      name: Session.changed, object: nil)
    NotificationCenter.default.addObserver(self, selector: #selector(background),
      name: UIApplication.didEnterBackgroundNotification, object: nil)
    NotificationCenter.default.addObserver(self, selector: #selector(bind),
      name: UIApplication.didBecomeActiveNotification, object: nil)
  }

  override func didMoveToWindow() {
    super.didMoveToWindow()
    bind()
  }

  @objc private func background() {
    if preview { onFailure() }
    detach()
  }

  private func detach() {
    video.track = nil
    opening?.cancel()
    opening = nil
    if let camera {
      self.camera = nil
      Task { try? await camera.stop() }
    }
  }

  @objc private func bind() {
    guard window != nil, UIApplication.shared.applicationState == .active else { return detach() }
    video.layoutMode = screen ? .fit : .fill
    if !preview {
      let participant = Session.current?.person(identity)
      let publication = participant?.publication(screen ? .screenShareVideo : .camera)
      if publication?.isMuted == false {
        video.track = publication?.track as? (Track & VideoTrackProtocol)
      } else {
        video.track = nil
      }
      return
    }
    guard opening == nil, camera == nil, Session.current == nil else { return }
    opening = Task { @MainActor [weak self] in
      let granted = await AVCaptureDevice.requestAccess(for: .video)
      guard !Task.isCancelled else { return }
      guard granted else { self?.onFailure(); return }
      let track = await LocalVideoTrack.createCameraTrack(options: GroupVideoQuality.preview)
      do {
        try await track.start()
        guard let self, !Task.isCancelled, self.window != nil, self.preview,
          UIApplication.shared.applicationState == .active, Session.current == nil else {
          try? await track.stop()
          return
        }
        self.camera = track
        self.video.track = track
      } catch {
        try? await track.stop()
        if !Task.isCancelled { self?.onFailure() }
      }
    }
  }
}

// A call's audio engine lives only while its SDK Room is active. The server
// reserves the same busy slot as CallKit personal calls. No CXProvider is
// created for rooms, and LiveKit manages AVAudioSession while in the room.
@MainActor
private final class Session: NSObject {
  static let changed = Notification.Name("SimpleChatGroupVideoChanged")
  static var current: Session?
  static func session(_ generation: Int) throws -> Session {
    guard let active = current, generation == active.generation else { throw GroupMediaError.unavailable }
    return active
  }

  let generation: Int
  let room: Room
  private let emit: ([String: Any]) -> Void
  private var observation: AnyCancellable?
  private var wasConnected = false
  private var wasSharing = false
  private var screenRequested = false
  private var startingScreen = false
  private var stoppingScreen = false
  private var screenStop = 0
  private var interruptedAudio = false
  private var micPermission = AVCaptureDevice.authorizationStatus(for: .audio) == .authorized
  private var needsMicUI = false
  private var micGeneration = 0
  private var micRequested = false
  private var initialDevices = true
  private(set) var activity: CallActivity?
  private var watching = Set<String>()
  private var viewers = Set<String>()
  private var knownPeers = Set<String>()
  private var subscriptions = [Track.Sid: Bool]()
  private var lastGrants: [String]?
  private var pip: AVPictureInPictureController?
  private var pipView: VideoView?
  private var pipIdentity: String?
  private var local: LocalParticipant { room.localParticipant }
  private var active: Bool { Self.current === self }

  private var canShare: Bool {
    #if canImport(ScreenCaptureKit)
    if #available(iOS 27, *) { return SCContentSharingPicker.shared.isAvailable }
    #endif
    return false
  }

  init(generation: Int, binding: String, startedAt: Double, emit: @escaping ([String: Any]) -> Void) {
    self.generation = generation
    self.emit = emit
    // Keep the TURN-only exercise local to disposable simulator builds.
    #if targetEnvironment(simulator)
    let relay = ProcessInfo.processInfo.environment["SIMPLECHAT_GROUP_PROBE_RELAY"] == "1"
    #else
    let relay = false
    #endif
    let options = RoomOptions(defaultScreenShareCaptureOptions: GroupVideoQuality.screen(),
      defaultVideoPublishOptions: GroupVideoQuality.publishing,
      // The app mutes on background. The SDK's automatic suspension would
      // resume a previously active camera on foreground without a new tap.
      adaptiveStream: true, dynacast: true, suspendLocalVideoTracksInBackground: false,
      singlePeerConnection: !relay)
    room = Room(connectOptions: ConnectOptions(autoSubscribe: false, iceTransportPolicy: relay ? .relay : .all),
      roomOptions: options)
    super.init()
    if UUID(uuidString: binding) != nil {
      activity = CallActivity(id: binding, startedAt: startedAt) { [weak self] action in
        await self?.control(action)
      }
    }
  }

  func join(url: String, token: String, mic: Bool, camera: Bool) async throws {
    initialDevices = UIApplication.shared.applicationState == .active
    let center = NotificationCenter.default
    center.addObserver(self, selector: #selector(background), name: UIApplication.didEnterBackgroundNotification, object: nil)
    center.addObserver(self, selector: #selector(locked), name: UIApplication.protectedDataWillBecomeUnavailableNotification, object: nil)
    center.addObserver(self, selector: #selector(interrupted), name: AVAudioSession.interruptionNotification, object: nil)
    center.addObserver(self, selector: #selector(activated), name: UIApplication.didBecomeActiveNotification, object: nil)
    observation = room.objectWillChange.receive(on: DispatchQueue.main).sink { [weak self] _ in
      self?.refresh()
    }
    do {
      try await room.connect(url: url, token: token)
      guard active else { return await room.disconnect() }
      refresh()
      if mic && initialDevices && UIApplication.shared.applicationState == .active {
        do { try await microphone(true, initial: true) }
        catch { message("Не удалось включить микрофон.") }
      }
      if camera && initialDevices && active && UIApplication.shared.applicationState == .active {
        do { try await setCamera(true) }
        catch { message("Не удалось включить камеру.") }
      }
    } catch {
      #if targetEnvironment(simulator)
      // SDK error messages can include signaling credentials. Only the
      // numeric error category is safe to use when diagnosing an ICE route.
      NSLog("Group media connect failed (%ld)", (error as? LiveKitError)?.type.rawValue ?? 0)
      #endif
      await leave()
      throw GroupMediaError.unavailable
    }
  }

  func leave() async {
    if active { Self.current = nil }
    activity?.end()
    observation?.cancel()
    NotificationCenter.default.removeObserver(self)
    stopPiP()
    NotificationCenter.default.post(name: Self.changed, object: nil)
    await room.disconnect()
  }

  func person(_ identity: String) -> Participant? {
    local.key == identity ? local : room.remoteParticipants.values.first { $0.key == identity }
  }

  private func message(_ text: String) {
    guard active else { return }
    emit(["generation": generation, "error": text])
  }

  private func snapshot(_ p: Participant) -> [String: Any] {
    ["identity": p.key, "local": p === local, "speaking": p.isSpeaking,
      "mic": p.isMicrophoneEnabled(), "camera": p.isCameraEnabled(),
      "sharing": p.isScreenShareEnabled(), "quality": p.qualityLabel,
      "watching": watching.contains(p.key) && p.publication(.screenShareVideo)?.isSubscribed == true]
  }

  private func refresh() {
    guard active else { return }
    switch room.connectionState {
    case .connected: wasConnected = true
    case .disconnected where wasConnected:
      wasConnected = false
      emit(["generation": generation, "state": "failed", "error": "Соединение со звонком прервано."])
      Task { await leave() }
      return
    case .reconnecting:
      activity?.observe(phase: "reconnecting", participants: 0, mic: false, micAvailable: false, sharing: false)
      subscriptions.removeAll()
      watching.removeAll()
      if screenRequested { Task { try? await screen(false, viewers: []) } }
      emit(["generation": generation, "state": "reconnecting", "sharing": false])
      return
    default: return
    }
    if wasSharing && !local.isScreenShareEnabled() {
      screenStop += 1
      screenRequested = false
      viewers.removeAll()
    }
    wasSharing = local.isScreenShareEnabled()
    let others = room.remoteParticipants.values
    updateActivity()
    let roster = Set(others.map(\.key))
    let departed = knownPeers.subtracting(roster)
    viewers.subtract(departed)
    watching.subtract(departed)
    knownPeers = roster
    let activeTracks = Set(others.flatMap { $0.trackPublications.keys })
    subscriptions = subscriptions.filter { activeTracks.contains($0.key) }
    for participant in others {
      for case let pub as RemoteTrackPublication in participant.trackPublications.values {
        let subscribed = pub.source == .microphone || pub.source == .camera ||
          (pub.source == .screenShareVideo && watching.contains(participant.key))
        guard subscriptions[pub.sid] != subscribed else { continue }
        subscriptions[pub.sid] = subscribed
        Task {
          do { try await pub.set(subscribed: subscribed) }
          catch { subscriptions.removeValue(forKey: pub.sid) }
        }
      }
    }
    if lastGrants != nil {
      Task { try? await restrictTracks() }
    }
    if let id = pipIdentity, person(id)?.isCameraEnabled() != true { stopPiP() }
    NotificationCenter.default.post(name: Self.changed, object: nil)
    emit(["generation": generation, "state": "connected",
      "participants": [snapshot(local)] + others.map(snapshot),
      "mic": local.isMicrophoneEnabled(), "camera": local.isCameraEnabled(), "sharing": wasSharing,
      "screenStop": screenStop,
      "canShare": canShare, "canPiP": AVPictureInPictureController.isPictureInPictureSupported()])
  }

  private var canEnableMic: Bool { !interruptedAudio && micPermission }

  @objc private func activated() {
    micPermission = AVCaptureDevice.authorizationStatus(for: .audio) == .authorized
    updateActivity()
  }

  private func updateActivity() {
    guard active, room.connectionState == .connected else { return }
    let mic = local.isMicrophoneEnabled()
    activity?.observe(phase: "connected", participants: room.remoteParticipants.count + 1,
      mic: mic, micAvailable: mic || (canEnableMic && !needsMicUI), sharing: local.isScreenShareEnabled())
  }

  private func control(_ action: CallActivityControl) async {
    guard active, room.connectionState == .connected else { return }
    switch action {
    case .microphone(let enabled):
      guard local.isMicrophoneEnabled() != enabled, !enabled || (canEnableMic && !needsMicUI) else { return }
      do { try await microphone(enabled, fromCard: true) }
      catch {
        needsMicUI = true
        updateActivity()
        message("Проверьте доступ к микрофону в приложении.")
      }
    case .stopScreen:
      guard local.isScreenShareEnabled() else { return }
      do { try await screen(false, viewers: []) }
      catch { message("Остановите трансляцию в системном меню.") }
    }
  }

  func microphone(_ enabled: Bool, fromCard: Bool = false, initial: Bool = false) async throws {
    micGeneration += 1
    let operation = micGeneration
    if enabled {
      if fromCard {
        micPermission = AVCaptureDevice.authorizationStatus(for: .audio) == .authorized
      } else {
        guard UIApplication.shared.applicationState == .active else { throw GroupMediaError.unavailable }
        micPermission = await AVCaptureDevice.requestAccess(for: .audio)
        guard UIApplication.shared.applicationState == .active, !initial || initialDevices
          else { throw GroupMediaError.unavailable }
      }
    }
    guard operation == micGeneration, active, !enabled || canEnableMic else { throw GroupMediaError.unavailable }
    micRequested = enabled
    try await local.setMicrophone(enabled: enabled)
    if enabled && (!active || interruptedAudio || (initial && !initialDevices) ||
      (operation != micGeneration && !micRequested)) {
      _ = try? await local.setMicrophone(enabled: false)
    }
    if !fromCard { needsMicUI = false }
    refresh()
  }

  func setCamera(_ enabled: Bool) async throws {
    var options: CameraCaptureOptions?
    if enabled {
      guard !screenRequested, await AVCaptureDevice.requestAccess(for: .video), active,
        UIApplication.shared.applicationState == .active else { throw GroupMediaError.unavailable }
      if local.publication(.camera) == nil {
        options = try await GroupVideoQuality.camera(position: .front, allowFallback: true)
        guard active, !screenRequested, UIApplication.shared.applicationState == .active
          else { throw GroupMediaError.unavailable }
      }
    }
    try await local.setCamera(enabled: enabled, captureOptions: options)
    if enabled && (!active || UIApplication.shared.applicationState != .active) {
      _ = try? await local.setCamera(enabled: false)
    }
    refresh()
  }

  func flip() async throws {
    guard local.isCameraEnabled(), let track = local.publication(.camera)?.track as? LocalVideoTrack,
      let capturer = track.capturer as? CameraCapturer else { throw GroupMediaError.unavailable }
    let next = try await GroupVideoQuality.camera(
      position: capturer.position == .front ? .back : .front, allowFallback: false)
    guard active, local.isCameraEnabled(), !screenRequested, UIApplication.shared.applicationState == .active
      else { throw GroupMediaError.unavailable }
    _ = try await capturer.set(options: next)
  }

  private func restrictTracks() async throws {
    // Whitelist only the ordinary tracks for everyone else. Apply before
    // publishing the first frame and on every change of audience or track.
    let shared = local.trackPublications.values.filter {
      $0.source == .camera || $0.source == .microphone
    }.map { $0.sid.stringValue }.sorted()
    let permissions: [ParticipantTrackPermission] = room.remoteParticipants.values.compactMap { p in
      guard let sid = p.sid?.stringValue else { return nil }
      return ParticipantTrackPermission(participantSid: sid, allTracksAllowed: viewers.contains(p.key),
        allowedTrackSids: shared)
    }
    let key = shared + permissions.map(\.participantSid).sorted() + viewers.sorted()
    guard lastGrants != key else { return }
    lastGrants = key
    do {
      try await local.setTrackSubscriptionPermissions(allParticipantsAllowed: false, trackPermissions: permissions)
    } catch {
      lastGrants = nil
      _ = try? await local.setScreenShare(enabled: false)
      throw GroupMediaError.unavailable
    }
  }

  // Audience changes may arrive after an intent stopped the capture. They
  // can only narrow/extend the allow-list, never open a new picker.
  func updateViewers(_ viewers: [String]) async throws {
    guard screenRequested, active, !viewers.isEmpty else { return }
    self.viewers = Set(viewers)
    try await restrictTracks()
  }

  func screen(_ enabled: Bool, viewers: [String]) async throws {
    if !enabled {
      guard !stoppingScreen else { return }
      stoppingScreen = true
      defer {
        stoppingScreen = false
        refresh()
      }
      screenRequested = false
      self.viewers.removeAll()
      do { try await local.setScreenShare(enabled: false) }
      catch {
        // A signaling failure must not keep the display capturer running.
        try? await local.publication(.screenShareVideo)?.track?.stop()
        try? await restrictTracks()
        throw error
      }
      try await restrictTracks()
      return
    }
    guard canShare, !viewers.isEmpty, !stoppingScreen, !startingScreen, !screenRequested,
      !local.isScreenShareEnabled(), UIApplication.shared.applicationState == .active
      else { throw GroupMediaError.unavailable }
    startingScreen = true
    defer { startingScreen = false }
    screenRequested = true
    do {
      try await updateViewers(viewers)
      guard screenRequested, active else { return }
      if local.isCameraEnabled() { try await setCamera(false) }
      guard screenRequested, active else { throw GroupMediaError.unavailable }
      try await local.set(source: .screenShareVideo, enabled: true, captureOptions: GroupVideoQuality.screen())
      if !active || !screenRequested { try await local.setScreenShare(enabled: false) }
      refresh()
    } catch {
      screenRequested = false
      self.viewers.removeAll()
      try? await restrictTracks()
      throw GroupMediaError.unavailable
    }
  }

  func watch(_ identity: String, enabled: Bool) {
    if enabled { watching.insert(identity) } else { watching.remove(identity) }
    refresh()
  }

  @objc private func background() {
    initialDevices = false
    Task { try? await setCamera(false) }
  }
  @objc private func locked() {
    background()
    stopPiP()
    if screenRequested { Task { try? await screen(false, viewers: []) } }
  }
  @objc private func interrupted(_ note: Notification) {
    interruptedAudio = note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt == AVAudioSession.InterruptionType.began.rawValue
    updateActivity()
    guard interruptedAudio else { return }
    locked()
    Task { try? await microphone(false) }
  }

  func pictureInPicture(_ identity: String) throws {
    guard let p = person(identity), p !== local, p.isCameraEnabled(),
      let track = p.publication(.camera)?.track as? RemoteVideoTrack,
      let window = UIApplication.shared.connectedScenes.compactMap({ ($0 as? UIWindowScene)?.keyWindow }).first,
      AVPictureInPictureController.isPictureInPictureSupported() else { throw GroupMediaError.unavailable }
    stopPiP()
    let content = AVPictureInPictureVideoCallViewController()
    content.preferredContentSize = CGSize(width: 640, height: 360)
    let view = VideoView(frame: content.view.bounds)
    view.autoresizingMask = [.flexibleWidth, .flexibleHeight]
    view.layoutMode = .fit
    view.renderMode = .sampleBuffer
    content.view.addSubview(view)
    view.track = track
    let source = AVPictureInPictureController.ContentSource(activeVideoCallSourceView: window,
      contentViewController: content)
    let controller = AVPictureInPictureController(contentSource: source)
    pipIdentity = identity
    pip = controller
    pipView = view
    Task {
      for _ in 0..<20 {
        guard pip === controller else { return }
        if controller.isPictureInPicturePossible {
          controller.startPictureInPicture()
          return
        }
        try? await Task.sleep(nanoseconds: 100_000_000)
      }
      if pip === controller { stopPiP(); message("Мини-окно недоступно.") }
    }
  }

  private func stopPiP() {
    pip?.stopPictureInPicture()
    pipView?.track = nil
    pipView = nil
    pip = nil
    pipIdentity = nil
  }
}

public final class GroupCallsModule: Module {
  // Expo delivers close synchronously but dispatches an async open. A route
  // that unmounts immediately must never start capturing after it has closed.
  @MainActor private var retiredThrough = 0
  @MainActor private var pending = 0
  @MainActor private weak var owned: Session?

  public func definition() -> ModuleDefinition {
    Name("SimpleChatGroupCalls")
    Events("snapshot")
    View(GroupVideoView.self) {
      Events("onFailure")
      Prop("identity") { (view, identity: String) in view.identity = identity }
      Prop("screen") { (view, enabled: Bool) in view.screen = enabled }
      Prop("preview") { (view, enabled: Bool) in view.preview = enabled }
    }

    AsyncFunction("open") { [weak self] (id: Int, url: String, token: String, mic: Bool,
        camera: Bool, binding: String, startedAt: Double) async throws in
      try await self?.start(id, url: url, token: token, mic: mic, camera: camera, binding: binding, startedAt: startedAt)
    }
    Function("queue") { (id: Int, waiting: Int) in
      Task { @MainActor in (try? Session.session(id))?.activity?.queue(waiting) }
    }
    Function("close") { [weak self] (id: Int) in
      Task { @MainActor [weak self] in
        guard let self else { return }
        self.retiredThrough = max(id, self.retiredThrough)
        if let room = self.owned, room.generation == id { await room.leave() }
      }
    }
    AsyncFunction("microphone") { (id: Int, enabled: Bool) async throws in
      try await Session.session(id).microphone(enabled)
    }
    AsyncFunction("camera") { (id: Int, enabled: Bool) async throws in
      try await Session.session(id).setCamera(enabled)
    }
    AsyncFunction("flip") { (id: Int) async throws in
      try await Session.session(id).flip()
    }
    AsyncFunction("screen") { (id: Int, enabled: Bool, viewers: [String]) async throws in
      try await Session.session(id).screen(enabled, viewers: viewers)
    }
    AsyncFunction("updateViewers") { (id: Int, viewers: [String]) async throws in
      try await Session.session(id).updateViewers(viewers)
    }
    AsyncFunction("watch") { (id: Int, identity: String, enabled: Bool) async throws in
      try await Session.session(id).watch(identity, enabled: enabled)
    }
    AsyncFunction("pip") { (id: Int, identity: String) async throws in
      try await Session.session(id).pictureInPicture(identity)
    }
    OnDestroy { [weak self] in
      Task { @MainActor [self] in
        self?.retiredThrough = Int.max
        await self?.owned?.leave()
      }
    }
  }

  @MainActor private func start(_ id: Int, url: String, token: String, mic: Bool, camera: Bool,
      binding: String, startedAt: Double) async throws {
    guard id > retiredThrough, id > pending else { return }
    pending = id
    if let active = Session.current { await active.leave() }
    guard id > retiredThrough, id == pending else { return }
    let session = Session(generation: id, binding: binding, startedAt: startedAt) { [weak self] event in
      self?.sendEvent("snapshot", event)
    }
    owned = session
    Session.current = session
    try await session.join(url: url, token: token, mic: mic, camera: camera)
  }
}
