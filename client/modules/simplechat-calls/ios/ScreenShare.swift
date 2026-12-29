import AVFoundation
import UIKit
import WebRTC
#if canImport(ScreenCaptureKit)
import ScreenCaptureKit
#endif

// Created only after peer consent and a second user gesture. Older systems
// can receive a remote screen without linking ScreenCaptureKit at launch.
final class ScreenShare: VideoInput {
  static var available: Bool {
    #if canImport(ScreenCaptureKit)
    if #available(iOS 27, *) { return SCContentSharingPicker.shared.isAvailable }
    #endif
    return false
  }

  let source = CallPeer.factory.videoSource(forScreenCast: true)
  let track: RTCVideoTrack
  let front = false
  private lazy var capturer = RTCVideoCapturer(delegate: source)
  private let onStop: (String?) -> Void
  private var ready: ((Bool) -> Void)?
  private var close: (() -> Void)?
  private var lockObserver: NSObjectProtocol?
  private var longSide = VideoQuality.profiles[0].screenSide
  private var shortSide = VideoQuality.profiles[0].screenShortSide
  private var fps = VideoQuality.profiles[0].screenFPS
  private var lastSent: UInt64 = 0
  private var latest: (CVPixelBuffer, CGImagePropertyOrientation)?
  private var scheduled: DispatchWorkItem?
  private(set) var captureSize: (width: Int, height: Int)?

  init(onStop: @escaping (String?) -> Void) {
    self.onStop = onStop
    track = CallPeer.factory.videoTrack(with: source, trackId: UUID().wire)
  }

  func constrain(longSide: Int, shortSide: Int = VideoQuality.profiles[0].screenShortSide, fps: Int) {
    self.longSide = max(2, min(VideoQuality.profiles[0].screenSide, longSide))
    self.shortSide = max(2, min(VideoQuality.profiles[0].screenShortSide, shortSide))
    self.fps = max(1, min(VideoQuality.profiles[0].screenFPS, fps))
  }

  func start(_ ready: @escaping (Bool) -> Void) {
    #if canImport(ScreenCaptureKit)
    if #available(iOS 27, *), Self.available, close == nil, track.isEnabled,
       UIApplication.shared.applicationState == .active, UIApplication.shared.isProtectedDataAvailable {
      let picker = ScreenPicker(owner: self)
      self.ready = ready
      close = { picker.close() }
      lockObserver = NotificationCenter.default.addObserver(
        forName: UIApplication.protectedDataWillBecomeUnavailableNotification,
        object: nil, queue: .main
      ) { [weak self] _ in self?.ended() }
      picker.present()
      return
    }
    #endif
    ready(false)
  }

  fileprivate func started() {
    let callback = ready
    ready = nil
    callback?(true)
    flush()
  }

  fileprivate func ended(_ error: String? = nil) {
    guard close != nil else { return }
    let callback = ready
    stop()
    if let callback { callback(false) }
    else { onStop(error) }
  }

  func stop() {
    track.isEnabled = false
    ready = nil
    latest = nil
    scheduled?.cancel()
    scheduled = nil
    if let lockObserver { NotificationCenter.default.removeObserver(lockObserver) }
    lockObserver = nil
    let finish = close
    close = nil
    finish?()
  }

  deinit { stop() }

  // Set adapted dimensions on the full pixel buffer. A fixed camera aspect
  // ratio here would crop the corners of landscape, portrait and iPad frames.
  static func frame(_ image: CVPixelBuffer, orientation: CGImagePropertyOrientation,
                    longSide: Int, shortSide: Int = VideoQuality.profiles[0].screenShortSide,
                    timestamp: Int64) -> RTCVideoFrame {
    let width = CVPixelBufferGetWidth(image)
    let height = CVPixelBufferGetHeight(image)
    let scale = min(1, Double(longSide) / Double(max(width, height)),
      Double(shortSide) / Double(min(width, height)))
    func fit(_ value: Int) -> Int32 { max(2, Int32(Double(value) * scale) & ~1) }
    let buffer = RTCCVPixelBuffer(pixelBuffer: image,
      adaptedWidth: fit(width), adaptedHeight: fit(height),
      cropWidth: Int32(width), cropHeight: Int32(height), cropX: 0, cropY: 0)
    let rotation: RTCVideoRotation
    switch orientation {
    case .right, .rightMirrored: rotation = ._90
    case .down, .downMirrored: rotation = ._180
    case .left, .leftMirrored: rotation = ._270
    default: rotation = ._0
    }
    return RTCVideoFrame(buffer: buffer, rotation: rotation, timeStampNs: timestamp)
  }

  fileprivate func accept(_ image: CVPixelBuffer, orientation: CGImagePropertyOrientation) {
    guard close != nil else { return }
    guard RTCCVPixelBuffer.supportedPixelFormats().contains(NSNumber(value: CVPixelBufferGetPixelFormatType(image))) else {
      return ended("Формат экрана не поддерживается.")
    }
    // The very first frame may arrive before startCapture completes. A still
    // screen may never deliver another frame, even after a burst of changes.
    captureSize = (CVPixelBufferGetWidth(image), CVPixelBufferGetHeight(image))
    latest = (image, orientation)
    flush()
  }

  private func flush() {
    guard close != nil, ready == nil, scheduled == nil, let (image, orientation) = latest else { return }
    guard UIApplication.shared.isProtectedDataAvailable else { return ended() }
    // iOS doesn't expose SCStreamConfiguration.minimumFrameInterval.
    let now = DispatchTime.now().uptimeNanoseconds
    let earliest = lastSent + 1_000_000_000 / UInt64(fps)
    if now < earliest {
      let work = DispatchWorkItem { [weak self] in
        self?.scheduled = nil
        self?.flush()
      }
      scheduled = work
      DispatchQueue.main.asyncAfter(deadline: DispatchTime(uptimeNanoseconds: earliest), execute: work)
      return
    }
    latest = nil
    lastSent = now
    let frame = Self.frame(image, orientation: orientation, longSide: longSide,
      shortSide: shortSide, timestamp: Int64(now))
    source.capturer(capturer, didCapture: frame)
  }
}

#if canImport(ScreenCaptureKit)
@available(iOS 27, *)
private final class ScreenPicker: NSObject, SCContentSharingPickerObserver, SCStreamDelegate, SCStreamOutput {
  private weak var owner: ScreenShare?
  private let picker = SCContentSharingPicker.shared
  private var stream: SCStream?

  init(owner: ScreenShare) { self.owner = owner }

  func present() {
    var configuration = SCContentSharingPickerConfiguration()
    configuration.showsMicrophoneControl = false
    configuration.showsCameraControl = false
    picker.defaultConfiguration = configuration
    picker.add(self)
    picker.isActive = true
    picker.present()
  }

  func close() {
    owner = nil
    picker.remove(self)
    picker.isActive = false
    if let stream {
      self.stream = nil
      try? stream.removeStreamOutput(self, type: .screen)
      stream.stopCapture { _ in }
    }
  }

  func contentSharingPicker(_ picker: SCContentSharingPicker, didCancelFor stream: SCStream?) {
    DispatchQueue.main.async { [weak self] in self?.owner?.ended() }
  }

  func contentSharingPickerStartDidFailWithError(_ error: Error) {
    DispatchQueue.main.async { [weak self] in self?.owner?.ended() }
  }

  func contentSharingPicker(_ picker: SCContentSharingPicker, didUpdateWith filter: SCContentFilter,
                            for stream: SCStream?) {
    DispatchQueue.main.async { [weak self] in
      guard let self, self.owner != nil, self.stream == nil, stream == nil else { return }
      let config = SCStreamConfiguration()
      config.capturesAudio = false
      let capture = SCStream(filter: filter, configuration: config, delegate: self)
      self.stream = capture
      do {
        try capture.addStreamOutput(self, type: .screen, sampleHandlerQueue: .main)
      } catch {
        self.owner?.ended()
        return
      }
      capture.startCapture { [weak self] error in
        DispatchQueue.main.async {
          guard let self, self.stream === capture, let owner = self.owner else {
            // The peer may have revoked permission during system presentation.
            if error == nil { capture.stopCapture { _ in } }
            return
          }
          if error != nil { owner.ended() }
          else { owner.started() }
        }
      }
    }
  }

  func stream(_ stream: SCStream, didStopWithError error: Error) {
    DispatchQueue.main.async { [weak self] in
      guard let self, self.stream === stream else { return }
      self.owner?.ended("Показ экрана остановлен системой.")
    }
  }

  func streamDidBecomeInactive(_ stream: SCStream) {
    DispatchQueue.main.async { [weak self] in
      guard let self, self.stream === stream else { return }
      self.owner?.ended()
    }
  }

  func stream(_ stream: SCStream, didOutputSampleBuffer sample: CMSampleBuffer, of type: SCStreamOutputType) {
    guard type == .screen, self.stream === stream, let owner else { return }
    let attachments = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false)
      as? [[SCStreamFrameInfo: Any]]
    let fields = attachments?.first
    if let raw = fields?[.status] as? Int, let status = SCFrameStatus(rawValue: raw) {
      switch status {
      case .complete, .started: break
      case .idle: return
      default: owner.ended(); return
      }
    }
    guard sample.isValid, let image = sample.imageBuffer else { return }
    let orientation = (fields?[.videoOrientation] as? UInt32).flatMap(CGImagePropertyOrientation.init(rawValue:))
    owner.accept(image, orientation: orientation ?? .up)
  }
}
#endif
