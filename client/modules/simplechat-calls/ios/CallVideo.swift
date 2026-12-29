import Foundation
import WebRTC

// A receiver track exists even before the sender has a camera. Show the
// participant's image only after WebRTC delivers an actual decoded frame.
private final class FirstVideoFrame: NSObject, RTCVideoRenderer {
  private let lock = NSLock()
  private var callback: (() -> Void)?

  init(_ callback: @escaping () -> Void) { self.callback = callback }

  func setSize(_ size: CGSize) {}
  func renderFrame(_ frame: RTCVideoFrame?) {
    guard frame != nil else { return }
    lock.lock()
    let complete = callback
    callback = nil
    lock.unlock()
    if let complete { DispatchQueue.main.async(execute: complete) }
  }
}

// A static screen may send a single frame, even before "on" crosses the
// signaling socket. Keep just the latest frame for this accepted request.
// The decoder writes from a WebRTC thread. Mounts and playback run on main.
final class RemoteScreenFrames: NSObject, RTCVideoRenderer {
  private let lock = NSLock()
  private var latest: RTCVideoFrame?
  private var scheduled = false
  private var stopped = false
  private var first: (() -> Void)?
  private let views = NSHashTable<AnyObject>.weakObjects()

  init(first: @escaping () -> Void) { self.first = first }

  private var frame: RTCVideoFrame? {
    lock.lock()
    defer { lock.unlock() }
    return latest
  }
  var ready: Bool { frame != nil }

  func setSize(_ size: CGSize) {}
  func renderFrame(_ frame: RTCVideoFrame?) {
    guard let frame else { return }
    lock.lock()
    defer { lock.unlock() }
    guard !stopped else { return }
    latest = frame
    guard !scheduled else { return }
    scheduled = true
    DispatchQueue.main.async { [weak self] in self?.display() }
  }

  private func display() {
    lock.lock()
    scheduled = false
    let frame = latest
    lock.unlock()
    guard let frame else { return }
    for case let view as RTCVideoRenderer in views.allObjects { show(frame, on: view) }
    first?()
    first = nil
  }

  private func show(_ frame: RTCVideoFrame, on view: RTCVideoRenderer) {
    let rotated = frame.rotation == ._90 || frame.rotation == ._270
    view.setSize(CGSize(width: Int(rotated ? frame.height : frame.width),
      height: Int(rotated ? frame.width : frame.height)))
    view.renderFrame(frame)
  }

  func add(_ view: RTCVideoRenderer) {
    views.add(view)
    if let frame { show(frame, on: view) }
  }

  func remove(_ view: RTCVideoRenderer) { views.remove(view) }

  func stop() {
    lock.lock()
    stopped = true
    latest = nil
    lock.unlock()
    views.removeAllObjects()
    first = nil
  }
}

// Confined to the main queue. A grant to receive is independent from permission
// to capture, and can never create a camera. Only local UI actions supply input.
final class CallVideo {
  private struct Incoming {
    let id: String
    let source: CallSource
    var camera: String
    var allow: Bool?
    let started: ContinuousClock.Instant = .now

    func expired(at now: ContinuousClock.Instant) -> Bool {
      allow == nil && started.duration(to: now) >= .seconds(20)
    }
  }

  private let change: () -> Void
  private var output: (([String: Any]) -> Void)?
  private var generation: Int?
  private var caller = false
  private var picking: VideoInput?
  private(set) var mediaV2 = false
  private var peerPresent = false
  var canShare: Bool { mediaV2 && peerPresent && enabled && remoteSource != .screen }
  private(set) var source = CallSource.none
  var remoteSource: CallSource { incoming?.allow == false ? .none : (incoming?.source ?? .none) }
  var remoteRequest: String? { remoteRequest(at: .now) }
  var screenReady: Bool { source == .screen && accepted && input == nil && picking == nil }
  var screenRequest: String? { source == .screen ? request : nil }
  var diagnostics = false
  private(set) var stats: [String: Any]?
  private(set) var quality = VideoQuality()
  private var sender: RTCRtpSender?
  private var receiver: RTCVideoTrack?
  private var observer: FirstVideoFrame?
  private var screenFrames: RemoteScreenFrames?
  private var screenStarted: ContinuousClock.Instant?
  private var incoming: Incoming?
  private var seen = Set<UUID>()
  private var autoAcceptUntil: ContinuousClock.Instant?
  private var resumeViewing = false
  private(set) var permissionEpoch = UUID()
  private var request: String?
  private var requestedAt: ContinuousClock.Instant?
  private var accepted = false
  private var decoded = false
  private var reported = false
  private var lastFrame: CallMediaState?
  private(set) var input: VideoInput?
  private(set) var enabled = false
  private(set) var notice: String?
  // Never feed a display capture back into its own preview.
  var localTrack: RTCVideoTrack? { source == .camera ? input?.track : nil }
  var remoteTrack: RTCVideoTrack? { decoded ? receiver : nil }
  var remoteScreen: RemoteScreenFrames? { decoded ? screenFrames : nil }
  var sending: Bool { accepted && sender != nil && input != nil }
  var camera: String {
    guard source != .none else { return "off" }
    guard sending else { return "requested" }
    return quality.paused ? "paused" : "on"
  }
  var remoteCamera: String {
    guard let incoming else { return "off" }
    guard let allow = incoming.allow else { return "requested" }
    if allow && incoming.camera == "paused" { return "paused" }
    return allow && decoded ? "on" : "off"
  }

  init(change: @escaping () -> Void) { self.change = change }

  func message(_ text: String?) {
    notice = text
    change()
  }

  func selected(video: Bool) {
    if video { autoAcceptUntil = .now.advanced(by: .seconds(20)) }
    else if input != nil { stopCamera("Собеседник ответил голосом.") }
  }

  func setInput(_ source: VideoInput) {
    guard self.source == .none else { return source.stop() }
    self.source = .camera
    input = source
    quality.sourceLevel = (source as? CallCamera)?.sourceLevel ?? 0
    notice = nil
    if incoming?.source == .camera && incoming?.allow == nil { incoming?.allow = true }
    if generation != nil { requestVideo() }
    update()
  }

  func cameraChanged(_ camera: CallCamera) {
    quality.sourceLevel = camera.sourceLevel
    applyLimits()
    if !quality.paused { notice = nil }
    change()
  }

  func requestScreen() {
    guard canShare, source != .screen else { return }
    stopCamera()
    // Cancel a camera prompt even when it has not yet produced a track.
    permissionEpoch = UUID()
    autoAcceptUntil = nil
    source = .screen
    notice = nil
    requestVideo()
    update()
  }

  func beginPicker(_ screen: VideoInput) -> Bool {
    guard screenReady else { screen.stop(); return false }
    picking = screen
    change()
    return true
  }

  func picked(_ screen: VideoInput, success: Bool) {
    guard picking === screen, accepted, mediaV2, source == .screen else { return screen.stop() }
    if !success { return stopCamera("Показ экрана отменён.") }
    picking = nil
    input = screen
    update()
  }

  func stopScreen(_ text: String? = nil) {
    if source == .screen { stopCamera(text) }
  }

  func peerLeft(generation: Int) {
    guard generation == self.generation, mediaV2, peerPresent else { return }
    peerPresent = false
    stopScreen("Собеседник отключился. Показ экрана остановлен.")
    if incoming?.source == .screen { decide(false) }
    change()
  }

  private func requestVideo() {
    request = UUID().wire
    requestedAt = .now
    accepted = false
  }

  func stopCamera(_ text: String? = nil) {
    guard source != .none else { return }
    source = .none
    sender?.track = nil
    picking?.stop()
    picking = nil
    input?.stop()
    input = nil
    quality.sourceLevel = 0
    quality.compactScreen = false
    accepted = false
    request = nil
    requestedAt = nil
    autoAcceptUntil = nil
    notice = text
    update()
  }

  private func remoteRequest(at now: ContinuousClock.Instant) -> String? {
    guard let generation, let incoming, incoming.allow != false, !incoming.expired(at: now) else { return nil }
    return "\(generation):\(incoming.id)"
  }

  // A tap can reach Swift after a different offer replaced the visible one.
  func decide(_ allow: Bool, remoteRequest id: String, at now: ContinuousClock.Instant = .now) {
    guard remoteRequest(at: now) == id else { return }
    decide(allow)
  }

  func decide(_ allow: Bool) {
    guard var current = incoming, current.allow == nil || (!allow && current.allow == true) else { return }
    current.allow = allow
    incoming = current
    update()
  }

  func suspend() {
    // Drop the sender immediately, even when reusing the PC after an ICE
    // restart. A new generation must acknowledge a fresh request ID.
    if incoming?.source == .camera && incoming?.allow == true { resumeViewing = true }
    output = nil
    generation = nil
    mediaV2 = false
    peerPresent = false
    seen.removeAll()
    stopScreen()
    lastFrame = nil
    sender?.track = nil
    sender = nil
    stopRendering()
    receiver = nil
    request = nil
    requestedAt = nil
    incoming = nil
    accepted = false
    enabled = false
    change()
  }

  func start(generation: Int, relay: Bool, v2: Bool = false, caller: Bool = false,
    output: @escaping ([String: Any]) -> Void) {
    self.generation = generation
    self.output = output
    self.mediaV2 = v2
    peerPresent = true
    self.caller = caller
    let manual = quality.manual
    let saving = quality.saving
    quality = VideoQuality(relay: relay)
    quality.manual = manual
    quality.saving = saving
    quality.sourceLevel = (input as? CallCamera)?.sourceLevel ?? 0
    reported = false
    if input != nil { requestVideo() }
    update()
  }

  func bind(_ transceiver: RTCRtpTransceiver) {
    guard generation != nil else { return }
    var direction: RTCRtpTransceiverDirection = .inactive
    guard transceiver.currentDirection(&direction), direction == .sendRecv,
      let track = transceiver.receiver.track as? RTCVideoTrack else { return unavailable() }
    enabled = true
    receiver = track
    sender = transceiver.sender
    update()
  }

  func unavailable() {
    let active = generation != nil || input != nil
    stopCamera()
    suspend()
    permissionEpoch = UUID()
    resumeViewing = false
    autoAcceptUntil = nil
    if active { message("Видео недоступно. Разговор продолжается голосом.") }
  }

  func close() {
    suspend()
    stopCamera()
    permissionEpoch = UUID()
    resumeViewing = false
    autoAcceptUntil = nil
  }

  func receive(_ frame: [String: Any]) {
    guard let media = CallMediaState.parse(frame, v2: mediaV2), media.generation == generation else { return }
    if media.source == .screen && !peerPresent { return }
    if let id = media.request {
      if incoming?.id.lowercased() == id.lowercased() {
        guard incoming?.source == media.source else { return }
      } else if mediaV2 {
        guard media.state == "requested", let key = UUID(uuidString: id), seen.insert(key).inserted else { return }
      }
    }
    // Only the first new snapshot can continue a previously visible stream.
    // An explicit video answer may still be waiting for camera permission.
    let resume = resumeViewing
    resumeViewing = false
    var respond = false
    if media.source == .none {
      if incoming != nil {
        incoming = nil
        stopRendering()
        respond = true
      }
    } else if let id = media.request {
      if incoming?.id.lowercased() != id.lowercased() {
        stopRendering()
        var decision: Bool?
        if media.source == .camera {
          if resume || source == .camera || (autoAcceptUntil.map { .now < $0 } ?? false) { decision = true }
        } else if source == .screen {
          // A simultaneous request is settled by the original caller role.
          if caller || accepted { decision = false }
          else { stopScreen("Собеседник уже предлагает показать экран.") }
        }
        autoAcceptUntil = nil
        incoming = Incoming(id: id, source: media.source, camera: media.state, allow: decision)
        respond = decision != nil
      } else {
        incoming?.camera = media.state
      }
    }
    if quality.remote != media.limit {
      quality.remote = media.limit
      applyLimits()
    }
    if let request, media.reply?.lowercased() == request {
      guard media.receive else {
        stopCamera(source == .screen ? "Собеседник отказался от показа экрана." : "Собеседник предпочёл остаться на аудио.")
        return
      }
      if !accepted {
        accepted = true
        requestedAt = nil
        respond = true
      }
    }
    update(signal: respond)
  }

  private func stopRendering() {
    if let observer { receiver?.remove(observer) }
    observer = nil
    if let screenFrames {
      receiver?.remove(screenFrames)
      screenFrames.stop()
    }
    screenFrames = nil
    screenStarted = nil
    decoded = false
  }

  private func watchFrames() {
    guard let receiver, let incoming, incoming.allow == true, let generation else { return stopRendering() }
    if incoming.source == .screen {
      guard incoming.camera == "on" || (incoming.camera == "requested" && screenStarted == nil)
        else { return stopRendering() }
      if screenFrames == nil {
        let frames = RemoteScreenFrames { [weak self] in self?.screenReadyToShow() }
        screenFrames = frames
        receiver.add(frames)
      }
      if incoming.camera == "on", screenStarted == nil { screenStarted = .now }
      screenReadyToShow()
      return
    }
    guard incoming.camera == "on" else { return stopRendering() }
    guard observer == nil, !decoded else { return }
    let started = ContinuousClock.now
    let watch = FirstVideoFrame { [weak self] in
      guard let self, self.generation == generation, self.incoming?.id == incoming.id,
        let observer = self.observer else { return }
      self.receiver?.remove(observer)
      self.observer = nil
      self.didDecode(generation: generation, started: started)
    }
    observer = watch
    receiver.add(watch)
  }

  private func screenReadyToShow() {
    guard !decoded, let screenStarted, let generation, screenFrames?.ready == true else { return }
    didDecode(generation: generation, started: screenStarted)
  }

  private func didDecode(generation: Int, started: ContinuousClock.Instant) {
    decoded = true
    if !reported {
      reported = true
      let elapsed = started.duration(to: .now).components
      let ms = elapsed.seconds * 1000 + elapsed.attoseconds / 1_000_000_000_000_000
      output?(["type": "video_frame", "generation": generation, "elapsed_ms": min(ms, 86_400_000)])
    }
    change()
  }

  private func update(signal: Bool = true) {
    watchFrames()
    if let sender, let input, accepted, !quality.paused, sender.track == nil {
      sender.track = input.track
      if sender.track == nil, let display = input as? ScreenShare {
        quality.compactScreen = true
        display.constrain(longSide: 640, fps: 6)
        sender.track = input.track
      }
      guard sender.track != nil else { return stopCamera("Не удалось передать видео.") }
      quality.apply(to: sender, input: input, screen: source == .screen)
    }
    if signal, let generation {
      let media = CallMediaState(generation: generation, source: source, state: camera, request: request,
        reply: incoming?.allow == nil ? nil : incoming?.id, receive: incoming?.allow == true,
        limit: mediaV2 && quality.saving ? .low : .auto)
      if lastFrame != media {
        lastFrame = media
        output?(media.frame(v2: mediaV2))
      }
    }
    change()
  }

  func tick() {
    if let requestedAt, requestedAt.duration(to: .now) >= .seconds(20) {
      stopCamera(source == .screen ? "Собеседник не ответил на предложение показа экрана." :
        "Собеседник не ответил на предложение видео.")
    }
    if incoming?.expired(at: .now) == true {
      decide(false)
    }
  }

  func limit(_ limit: VideoLimit) {
    quality.manual = limit
    applyLimits()
    change()
  }

  func saveTraffic(_ saving: Bool) {
    guard quality.saving != saving else { return }
    quality.saving = saving
    applyLimits()
    update()
  }

  private func applyLimits() {
    guard let sender, let input, accepted, sender.track != nil else { return }
    quality.apply(to: sender, input: input, screen: source == .screen)
  }

  func adapt(_ sample: VideoNetwork, stats: [String: Any]) {
    self.stats = stats
    guard quality.update(sample, transmitting: sending, camera: (input as? CallCamera)?.maximumMode,
      screen: (input as? ScreenShare)?.captureSize), let sender, input != nil, accepted else {
      if diagnostics { change() }
      return
    }
    if quality.paused {
      sender.track = nil
      (input as? CallCamera)?.constrain(quality.profile)
      notice = "Слабая связь. Передача видео приостановлена."
    } else {
      notice = nil
      applyLimits()
    }
    update()
  }
}
