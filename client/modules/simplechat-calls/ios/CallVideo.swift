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

// Confined to the main queue. A grant to receive is independent from permission
// to capture, and can never create a camera. Only local UI actions supply input.
final class CallVideo {
  private struct Incoming {
    let id: String
    var camera: String
    var allow: Bool?
    let started: ContinuousClock.Instant = .now
  }

  private let change: () -> Void
  private var output: (([String: Any]) -> Void)?
  private var generation: Int?
  private var sender: RTCRtpSender?
  private var receiver: RTCVideoTrack?
  private var observer: FirstVideoFrame?
  private var incoming: Incoming?
  private var autoAcceptUntil: ContinuousClock.Instant?
  private var resumeViewing = false
  private(set) var permissionEpoch = UUID()
  private var request: String?
  private var requestedAt: ContinuousClock.Instant?
  private var accepted = false
  private var quality = VideoQuality()
  private var decoded = false
  private var reported = false
  private var lastFrame: NSDictionary?
  private(set) var input: VideoInput?
  private(set) var enabled = false
  private(set) var notice: String?
  var localTrack: RTCVideoTrack? { input?.track }
  var remoteTrack: RTCVideoTrack? { decoded ? receiver : nil }
  var sending: Bool { accepted && sender != nil && input != nil }
  var camera: String {
    guard input != nil else { return "off" }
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
    guard input == nil else { return }
    input = source
    notice = nil
    if incoming?.allow == nil { incoming?.allow = true }
    if generation != nil { requestVideo() }
    update()
  }

  private func requestVideo() {
    request = UUID().wire
    requestedAt = .now
    accepted = false
  }

  func stopCamera(_ text: String? = nil) {
    guard input != nil else { return }
    sender?.track = nil
    input?.stop()
    input = nil
    accepted = false
    request = nil
    requestedAt = nil
    autoAcceptUntil = nil
    notice = text
    update()
  }

  func decide(_ allow: Bool) {
    guard var current = incoming, current.allow == nil else { return }
    current.allow = allow
    incoming = current
    update()
  }

  func suspend() {
    // Drop the sender immediately, even when reusing the PC after an ICE
    // restart. A new generation must acknowledge a fresh request ID.
    if incoming?.allow == true { resumeViewing = true }
    output = nil
    generation = nil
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

  func start(generation: Int, relay: Bool, output: @escaping ([String: Any]) -> Void) {
    self.generation = generation
    self.output = output
    quality = VideoQuality(relay: relay)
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
    guard let generation, generation == frame["generation"] as? Int,
      let state = frame["camera"] as? String else { return }
    // Only the first new snapshot can continue a previously visible stream.
    // An explicit video answer may still be waiting for camera permission.
    let resume = resumeViewing
    resumeViewing = false
    var respond = false
    if state == "off" {
      if incoming != nil {
        incoming = nil
        stopRendering()
        respond = true
      }
    } else if let id = frame["request_id"] as? String {
      if incoming?.id != id {
        stopRendering()
        let auto = resume || input != nil || (autoAcceptUntil.map { .now < $0 } ?? false)
        autoAcceptUntil = nil
        incoming = Incoming(id: id, camera: state, allow: auto ? true : nil)
        respond = auto
      } else {
        incoming?.camera = state
      }
    }
    if let request, frame["reply_to"] as? String == request {
      guard frame["receive"] as? Bool == true else {
        stopCamera("Собеседник предпочёл остаться на аудио.")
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
    decoded = false
  }

  private func watchFrames() {
    guard let receiver, let incoming, incoming.allow == true, incoming.camera == "on",
      let generation else { return stopRendering() }
    guard observer == nil, !decoded else { return }
    let started = ContinuousClock.now
    let watch = FirstVideoFrame { [weak self] in
      guard let self, self.generation == generation, self.incoming?.id == incoming.id,
        let observer = self.observer else { return }
      self.receiver?.remove(observer)
      self.observer = nil
      self.decoded = true
      if !self.reported {
        self.reported = true
        let elapsed = started.duration(to: .now).components
        let ms = elapsed.seconds * 1000 + elapsed.attoseconds / 1_000_000_000_000_000
        self.output?(["type": "video_frame", "generation": generation, "elapsed_ms": min(ms, 86_400_000)])
      }
      self.change()
    }
    observer = watch
    receiver.add(watch)
  }

  private func update(signal: Bool = true) {
    watchFrames()
    if let sender, let input, accepted, !quality.paused, sender.track == nil {
      sender.track = input.track
      guard sender.track != nil else { return stopCamera("Не удалось передать видео.") }
      quality.apply(to: sender, source: input.source)
    }
    if signal, let generation {
      let frame: [String: Any] = ["type": "media", "generation": generation, "camera": camera,
        "request_id": request ?? NSNull() as Any,
        "reply_to": (incoming?.allow == nil ? nil : incoming?.id) ?? NSNull() as Any,
        "receive": incoming?.allow == true]
      if lastFrame?.isEqual(to: frame) != true {
        lastFrame = frame as NSDictionary
        output?(frame)
      }
    }
    change()
  }

  func tick() {
    if let requestedAt, requestedAt.duration(to: .now) >= .seconds(20) {
      stopCamera("Собеседник не ответил на предложение видео.")
    }
    if let incoming, incoming.allow == nil, incoming.started.duration(to: .now) >= .seconds(20) {
      decide(false)
    }
  }

  func adapt(_ sample: VideoNetwork) {
    guard let sender, let input, accepted, quality.update(sample) else { return }
    if quality.paused {
      sender.track = nil
      notice = "Слабая связь. Передача видео приостановлена."
    } else {
      notice = nil
      if sender.track != nil { quality.apply(to: sender, source: input.source) }
    }
    update()
  }
}
