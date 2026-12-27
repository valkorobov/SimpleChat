import AVKit
import WebRTC

// This renderer is retained by the native call independently of the React
// view used for the transition. It only ever receives the remote video track.
final class CallPiP: NSObject, AVPictureInPictureControllerDelegate {
  static var available: Bool { AVPictureInPictureController.isPictureInPictureSupported() }
  private let change: () -> Void
  private(set) var active = false
  private var controller: AVPictureInPictureController?
  private var track: RTCVideoTrack?
  private var renderer: PiPRenderer?
  private var display: PiPDisplay?
  private var requested = false

  init(change: @escaping () -> Void) {
    self.change = change
    super.init()
    // Returning via the app icon need not trigger AVKit's restore callback.
    NotificationCenter.default.addObserver(self, selector: #selector(stop),
      name: UIApplication.willEnterForegroundNotification, object: nil)
  }

  func start(track: RTCVideoTrack, view: UIView) {
    guard Self.available, controller == nil, view.window != nil else { return }
    let content = AVPictureInPictureVideoCallViewController()
    let display = PiPDisplay(frame: content.view.bounds)
    display.autoresizingMask = [.flexibleWidth, .flexibleHeight]
    content.view.addSubview(display)
    let source = AVPictureInPictureController.ContentSource(
      activeVideoCallSourceView: view, contentViewController: content)
    let pip = AVPictureInPictureController(contentSource: source)
    pip.canStartPictureInPictureAutomaticallyFromInline = false
    pip.delegate = self
    controller = pip
    self.track = track
    self.display = display

    let renderer = PiPRenderer { [weak self, weak pip, weak content] sample, size, rotation in
      guard let self, let pip, let content, pip === self.controller else { return }
      if content.preferredContentSize != size { content.preferredContentSize = size }
      guard display.show(sample, rotation: rotation) else { return }
      // AVKit may need several frames before the new source is eligible.
      if !self.requested && pip.isPictureInPicturePossible {
        self.requested = true
        pip.startPictureInPicture()
      }
    }
    self.renderer = renderer
    track.add(renderer)
    DispatchQueue.main.asyncAfter(deadline: .now() + 5) { [weak self, weak pip] in
      guard let self, let pip, pip === self.controller, !self.active else { return }
      self.stop()
    }
  }

  @objc func stop() {
    guard let pip = controller else { return }
    controller = nil
    pip.delegate = nil
    if let renderer { track?.remove(renderer) }
    renderer = nil
    track = nil
    display?.clear()
    display = nil
    pip.stopPictureInPicture()
    pip.contentSource = nil
    requested = false
    active = false
    change()
  }

  func pictureInPictureControllerDidStartPictureInPicture(_ pip: AVPictureInPictureController) {
    guard controller === pip else { return }
    active = true
    change()
  }

  func pictureInPictureControllerDidStopPictureInPicture(_ pip: AVPictureInPictureController) {
    if controller === pip { stop() }
  }

  func pictureInPictureController(_ pip: AVPictureInPictureController, failedToStartPictureInPictureWithError error: Error) {
    if controller === pip { stop() }
  }

  func pictureInPictureController(_ pip: AVPictureInPictureController,
    restoreUserInterfaceForPictureInPictureStopWithCompletionHandler completion: @escaping (Bool) -> Void) {
    guard controller === pip else { completion(false); return }
    active = false
    change()
    completion(true)
  }
}

private final class PiPDisplay: UIView {
  private let video = AVSampleBufferDisplayLayer()
  private var rotation = RTCVideoRotation._0

  override init(frame: CGRect) {
    super.init(frame: frame)
    backgroundColor = .black
    video.videoGravity = .resizeAspect
    layer.addSublayer(video)
  }

  required init?(coder: NSCoder) { nil }

  override func layoutSubviews() {
    super.layoutSubviews()
    let sideways = rotation == ._90 || rotation == ._270
    CATransaction.begin()
    CATransaction.setDisableActions(true)
    video.bounds = sideways ? CGRect(x: 0, y: 0, width: bounds.height, height: bounds.width) : bounds
    video.position = CGPoint(x: bounds.midX, y: bounds.midY)
    video.setAffineTransform(CGAffineTransform(rotationAngle: CGFloat(rotation.rawValue) * .pi / 180))
    CATransaction.commit()
  }

  func show(_ sample: CMSampleBuffer, rotation: RTCVideoRotation) -> Bool {
    if rotation != self.rotation {
      self.rotation = rotation
      setNeedsLayout()
    }
    if #available(iOS 17, *) {
      let renderer = video.sampleBufferRenderer
      if renderer.status == .failed { renderer.flush() }
      guard renderer.isReadyForMoreMediaData else { return false }
      renderer.enqueue(sample)
    } else {
      if video.status == .failed { video.flush() }
      guard video.isReadyForMoreMediaData else { return false }
      video.enqueue(sample)
    }
    return true
  }

  func clear() {
    video.isHidden = true
    if #available(iOS 17, *) {
      video.sampleBufferRenderer.flush(removingDisplayedImage: true, completionHandler: nil)
    } else { video.flushAndRemoveImage() }
    removeFromSuperview()
  }
}

private final class PiPRenderer: NSObject, RTCVideoRenderer {
  private let sink: (CMSampleBuffer, CGSize, RTCVideoRotation) -> Void
  private let converter = PiPFrames()
  private let queue = DispatchQueue(label: "SimpleChat.calls.pip", qos: .userInitiated)
  private let slot = DispatchSemaphore(value: 1)

  init(sink: @escaping (CMSampleBuffer, CGSize, RTCVideoRotation) -> Void) { self.sink = sink }

  func setSize(_ size: CGSize) {}

  func renderFrame(_ frame: RTCVideoFrame?) {
    guard let frame, slot.wait(timeout: .now()) == .success else { return }
    queue.async {
      guard let sample = self.converter.sample(frame) else { self.slot.signal(); return }
      let sideways = frame.rotation == ._90 || frame.rotation == ._270
      let width = Int(frame.width), height = Int(frame.height)
      let size = CGSize(width: sideways ? height : width, height: sideways ? width : height)
      DispatchQueue.main.async {
        self.sink(sample, size, frame.rotation)
        self.slot.signal()
      }
    }
  }
}

final class PiPFrames {
  private let pool = CallPixelPool(kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange)

  func sample(_ frame: RTCVideoFrame) -> CMSampleBuffer? {
    guard let image = pixels(frame) else { return nil }
    var format: CMVideoFormatDescription?
    guard CMVideoFormatDescriptionCreateForImageBuffer(allocator: nil, imageBuffer: image,
      formatDescriptionOut: &format) == noErr, let format else { return nil }
    var timing = CMSampleTimingInfo(duration: .invalid,
      presentationTimeStamp: CMTime(value: frame.timeStampNs, timescale: 1_000_000_000), decodeTimeStamp: .invalid)
    var sample: CMSampleBuffer?
    guard CMSampleBufferCreateReadyWithImageBuffer(allocator: nil, imageBuffer: image,
      formatDescription: format, sampleTiming: &timing, sampleBufferOut: &sample) == noErr,
      let sample else { return nil }
    sample.sampleAttachments[0][.displayImmediately] = true
    return sample
  }

  private func pixels(_ frame: RTCVideoFrame) -> CVPixelBuffer? {
    if let cv = frame.buffer as? RTCCVPixelBuffer, !cv.requiresCropping(),
       !cv.requiresScaling(toWidth: frame.width, height: frame.height) { return cv.pixelBuffer }
    // Software decoders (e.g. VP8) give us three I420 planes. AVKit expects
    // NV12, with interleaved chroma and independently padded rows.
    let planar = frame.buffer.toI420()
    let width = Int(planar.width), height = Int(planar.height)
    guard let output = pool.buffer(width: width, height: height),
          CVPixelBufferLockBaseAddress(output, []) == kCVReturnSuccess else { return nil }
    defer { CVPixelBufferUnlockBaseAddress(output, []) }
    guard let y = CVPixelBufferGetBaseAddressOfPlane(output, 0),
          let uv = CVPixelBufferGetBaseAddressOfPlane(output, 1) else { return nil }
    let yStride = CVPixelBufferGetBytesPerRowOfPlane(output, 0)
    let uvStride = CVPixelBufferGetBytesPerRowOfPlane(output, 1)
    for row in 0..<height {
      memcpy(y + row * yStride, planar.dataY + row * Int(planar.strideY), width)
    }
    for row in 0..<Int(planar.chromaHeight) {
      let line = (uv + row * uvStride).assumingMemoryBound(to: UInt8.self)
      let u = planar.dataU + row * Int(planar.strideU)
      let v = planar.dataV + row * Int(planar.strideV)
      for col in 0..<Int(planar.chromaWidth) {
        line[2 * col] = u[col]
        line[2 * col + 1] = v[col]
      }
    }
    return output
  }
}
