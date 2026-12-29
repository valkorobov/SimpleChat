import AVFoundation
import Vision
import WebRTC

// One outbound source at a time. Camera previews use the sender's exact
// track, including its effect. Screens have no local preview.
protocol VideoInput: AnyObject {
  var track: RTCVideoTrack { get }
  var source: RTCVideoSource { get }
  var front: Bool { get }
  func stop()
}

// Choose an integer rate the selected AVFoundation format actually accepts.
// If the device requires a faster rate than requested, the source drops frames.
struct CameraMode {
  let width: Int
  let height: Int
  let fps: Int

  init?(width: Int, height: Int, rates: [ClosedRange<Double>], limit: VideoProfile) {
    let candidates: [Int] = rates.compactMap { range in
      let first = max(1, Int(range.lowerBound.rounded(.up)))
      let last = min(VideoQuality.profiles[0].fps, Int(range.upperBound.rounded(.down)))
      guard first <= last else { return nil }
      return min(max(first, limit.fps), last)
    }
    guard width > 0, height > 0, let fps = candidates.min(by: {
      abs($0 - limit.fps) < abs($1 - limit.fps)
    }) else { return nil }
    self.width = width
    self.height = height
    self.fps = fps
  }

  var level: Int {
    // A lower-resolution camera can still benefit from 120 fps.
    VideoQuality.profiles.lastIndex {
      $0.width >= max(width, height) && $0.height >= min(width, height) && $0.fps >= fps
    } ?? 0
  }

  func score(_ limit: VideoProfile, preferred: Bool) -> (Int, Int, Int, Int) {
    let size = limit.fit(width: width, height: height)
    return (Int(size.width) * Int(size.height), min(fps, limit.fps), -width * height * fps, preferred ? 1 : 0)
  }
}

final class CallCamera: VideoInput {
  let track: RTCVideoTrack
  let source: RTCVideoSource
  private let capture: RTCCameraVideoCapturer
  private let frames: CameraFrames
  private(set) var front = true
  private var running = false
  private var switching = false
  private var blur: Bool
  private var requested = VideoQuality.profiles[VideoLimit.hd.level]
  private var fallback = false
  private(set) var sourceLevel = 0
  private(set) var maximumMode: CameraMode?
  private var observers = [NSObjectProtocol]()
  private let changed: (CallCamera, String?) -> Void

  static var available: Bool {
    !RTCCameraVideoCapturer.captureDevices().isEmpty
  }

  static let canBlur = Bundle.main.object(forInfoDictionaryKey: "SimpleChatDisableCallBlur") as? Bool != true
    && !VNGeneratePersonSegmentationRequest.supportedRevisions.isEmpty

  init(blur: Bool = false, changed: @escaping (CallCamera, String?) -> Void) {
    self.changed = changed
    self.blur = blur
    source = CallPeer.factory.videoSource()
    track = CallPeer.factory.videoTrack(with: source, trackId: UUID().wire)
    frames = CameraFrames(destination: source, blur: blur)
    capture = RTCCameraVideoCapturer(delegate: frames)
    frames.failed = { [weak self] in
      guard let self, self.running else { return }
      self.changed(self, "Камера остановлена. Размытие недоступно. Чтобы продолжить без эффекта, отключите его.")
    }
    // CallKit owns the voice route, including an attached Bluetooth headset.
    capture.captureSession.automaticallyConfiguresApplicationAudioSession = false
    for name in [AVCaptureSession.wasInterruptedNotification, AVCaptureSession.runtimeErrorNotification] {
      observers.append(NotificationCenter.default.addObserver(forName: name,
        object: capture.captureSession, queue: .main) { [weak self] _ in
          guard let self, self.running else { return }
          self.changed(self, "Камера недоступна. Разговор продолжается голосом.")
        })
    }
  }

  func setBlur(_ enabled: Bool) {
    guard enabled != blur else { return }
    blur = enabled
    frames.reset(blur: enabled, switching: true)
    if running && !switching && !start(front: front) {
      changed(self, "Камера недоступна. Разговор продолжается голосом.")
    }
  }

  func constrain(_ profile: VideoProfile) {
    guard requested != profile else { return }
    requested = profile
    if running && !switching { _ = start(front: front) }
  }

  private func mode(for device: AVCaptureDevice, limit: VideoProfile) -> (AVCaptureDevice.Format, CameraMode)? {
    let preferred = capture.preferredOutputPixelFormat()
    var best: (AVCaptureDevice.Format, CameraMode)?
    var score = (0, 0, 0, 0)
    for format in RTCCameraVideoCapturer.supportedFormats(for: device) {
      let size = CMVideoFormatDescriptionGetDimensions(format.formatDescription)
      guard let mode = CameraMode(width: Int(size.width), height: Int(size.height),
        rates: format.videoSupportedFrameRateRanges.map { $0.minFrameRate...$0.maxFrameRate },
        limit: limit) else { continue }
      let rank = mode.score(limit, preferred: CMFormatDescriptionGetMediaSubType(format.formatDescription) == preferred)
      if rank > score {
        score = rank
        best = (format, mode)
      }
    }
    return best
  }

  func start(front: Bool) -> Bool {
    if switching { return true }
    let devices = RTCCameraVideoCapturer.captureDevices()
    guard let device = devices.first(where: { $0.position == (front ? .front : .back) })
      ?? (running ? nil : devices.first) else { return false }
    let flipping = running && self.front != front
    let safe = blur || (fallback && !flipping)
    let target = requested
    let effect = blur
    let limit = safe && target.height > 720 ? VideoQuality.profiles[VideoLimit.hd.level] : target
    guard let (format, selected) = mode(for: device, limit: limit),
          let (_, maximum) = mode(for: device, limit: VideoQuality.profiles[0]) else { return false }
    if flipping { fallback = false }
    // Measure against the camera's full capability, not the current network
    // restriction. Otherwise a single downgrade would become permanent.
    sourceLevel = max(maximum.level, safe ? VideoLimit.hd.level : 0)
    maximumMode = maximum
    switching = true
    frames.reset(switching: true)
    running = true
    let size = limit.fit(width: selected.width, height: selected.height)
    source.adaptOutputFormat(toWidth: size.width, height: size.height, fps: Int32(min(selected.fps, limit.fps)))
    capture.startCapture(with: device, format: format, fps: selected.fps) { [weak self] error in
      DispatchQueue.main.async {
        guard let self, self.running else { return }
        self.switching = false
        self.front = device.position == .front
        if error != nil && limit.height > 720 { self.fallback = true }
        if target != self.requested || effect != self.blur || (error != nil && limit.height > 720) {
          if self.start(front: self.front) { return }
        }
        self.frames.reset(switching: false)
        self.changed(self, error == nil ? nil : "Не удалось включить камеру. Разговор продолжается голосом.")
      }
    }
    return true
  }

  func stop() {
    frames.stop()
    track.isEnabled = false
    for observer in observers { NotificationCenter.default.removeObserver(observer) }
    observers.removeAll()
    guard running else { return }
    running = false
    capture.stopCapture()
  }

  deinit { stop() }
}
