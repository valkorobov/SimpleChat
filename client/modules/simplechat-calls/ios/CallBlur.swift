import CoreImage
import Vision
import WebRTC

// A pool belongs to one serial renderer. Outstanding buffers remain valid
// when a rotation or a quality change replaces the pool.
final class CallPixelPool {
  private let format: OSType
  private var size = CGSize.zero
  private var pool: CVPixelBufferPool?

  init(_ format: OSType) { self.format = format }

  func buffer(width: Int, height: Int) -> CVPixelBuffer? {
    guard width > 0, height > 0 else { return nil }
    let next = CGSize(width: width, height: height)
    if pool == nil || size != next {
      let attributes: [CFString: Any] = [
        kCVPixelBufferPixelFormatTypeKey: format,
        kCVPixelBufferWidthKey: width, kCVPixelBufferHeightKey: height,
        kCVPixelBufferIOSurfacePropertiesKey: [:]
      ]
      guard CVPixelBufferPoolCreate(nil, nil, attributes as CFDictionary, &pool) == kCVReturnSuccess else { return nil }
      size = next
    }
    guard let pool else { return nil }
    var result: CVPixelBuffer?
    let limit = [kCVPixelBufferPoolAllocationThresholdKey: 8] as CFDictionary
    guard CVPixelBufferPoolCreatePixelBufferWithAuxAttributes(nil, pool, limit, &result) == kCVReturnSuccess else { return nil }
    return result
  }
}

final class PersonBlur {
  private let context = CIContext(options: [.cacheIntermediates: false])
  private let pool = CallPixelPool(kCVPixelFormatType_32BGRA)
  private let request = VNGeneratePersonSegmentationRequest()

  init() {
    request.qualityLevel = .fast
    request.outputPixelFormat = kCVPixelFormatType_OneComponent8
  }

  func render(_ frame: RTCVideoFrame) throws -> RTCVideoFrame {
    guard ProcessInfo.processInfo.thermalState.rawValue < ProcessInfo.ThermalState.serious.rawValue,
      let pixel = frame.buffer as? RTCCVPixelBuffer
    else { throw CallError.unavailable }

    // Segment upright, then transform the mask back to sensor coordinates.
    let rotation: CGImagePropertyOrientation
    let inverse: CGImagePropertyOrientation
    switch frame.rotation {
    case ._90: (rotation, inverse) = (.right, .left)
    case ._180: (rotation, inverse) = (.down, .down)
    case ._270: (rotation, inverse) = (.left, .right)
    default: (rotation, inverse) = (.up, .up)
    }
    let image = CIImage(cvPixelBuffer: pixel.pixelBuffer)
    let handler = VNImageRequestHandler(ciImage: image.oriented(rotation))
    try handler.perform([request])
    guard let result = request.results?.first else { throw CallError.unavailable }
    let mask = CIImage(cvPixelBuffer: result.pixelBuffer).oriented(inverse)
    return try composite(frame, image: image, mask: mask)
  }

  func composite(_ frame: RTCVideoFrame, image: CIImage, mask: CIImage) throws -> RTCVideoFrame {
    guard let output = pool.buffer(width: Int(frame.width), height: Int(frame.height)),
          !mask.extent.isEmpty else { throw CallError.unavailable }
    let scale = CGAffineTransform(scaleX: image.extent.width / mask.extent.width,
                                  y: image.extent.height / mask.extent.height)
    let blurred = image.clampedToExtent().applyingGaussianBlur(sigma: 18).cropped(to: image.extent)
    let matte = mask.clampedToExtent().transformed(by: scale).cropped(to: image.extent)
    let composite = image.applyingFilter("CIBlendWithMask", parameters: [
      kCIInputBackgroundImageKey: blurred, kCIInputMaskImageKey: matte
    ])
    let task = try context.startTask(toRender: composite, to: CIRenderDestination(pixelBuffer: output))
    _ = try task.waitUntilCompleted()
    return RTCVideoFrame(buffer: RTCCVPixelBuffer(pixelBuffer: output),
                         rotation: frame.rotation, timeStampNs: frame.timeStampNs)
  }
}

// The preview and sender both consume the delegate's output. No path from
// the capturer bypasses this gate while an effect is requested.
final class CameraFrames: NSObject, RTCVideoCapturerDelegate {
  private let destination: RTCVideoCapturerDelegate
  private let lock = NSLock()
  private let queue = DispatchQueue(label: "SimpleChat.calls.blur", qos: .userInitiated)
  private let render: (RTCVideoFrame, Int) throws -> RTCVideoFrame
  private var blur: Bool
  private var stopped = false
  private var switching = false
  private var epoch = 0
  private var busy = false
  private var pending: (RTCVideoCapturer, RTCVideoFrame, Int)?
  var failed: (() -> Void)?

  init(destination: RTCVideoCapturerDelegate, blur: Bool,
       render: ((RTCVideoFrame) throws -> RTCVideoFrame)? = nil) {
    self.destination = destination
    self.blur = blur
    // Vision is stateful. Never carry masks across a camera/effect switch.
    var processor: PersonBlur?
    var session: Int?
    self.render = { frame, version in
      if let render { return try render(frame) }
      if session != version {
        processor = PersonBlur()
        session = version
      }
      guard let processor else { throw CallError.unavailable }
      return try processor.render(frame)
    }
  }

  func reset(blur: Bool? = nil, switching: Bool? = nil) {
    lock.withLock {
      if let blur { self.blur = blur }
      if let switching { self.switching = switching }
      epoch += 1
      pending = nil
    }
  }

  func stop() {
    lock.withLock {
      stopped = true
      pending = nil
    }
  }

  func capturer(_ capturer: RTCVideoCapturer, didCapture frame: RTCVideoFrame) {
    lock.withLock {
      guard !stopped, !switching else { return }
      guard blur else {
        destination.capturer(capturer, didCapture: frame)
        return
      }
      pending = (capturer, frame, epoch)
      guard !busy else { return }
      busy = true
      queue.async { [weak self] in self?.process() }
    }
  }

  private func process() {
    while true {
      let next = lock.withLock {
        defer { pending = nil }
        if pending == nil { busy = false }
        return pending
      }
      guard let (capturer, frame, version) = next else { return }
      let output = autoreleasepool { try? render(frame, version) }
      lock.withLock {
        guard !stopped, epoch == version else { return }
        guard let output else {
          stopped = true
          pending = nil
          DispatchQueue.main.async { [weak self] in self?.failed?() }
          return
        }
        destination.capturer(capturer, didCapture: output)
      }
    }
  }
}
