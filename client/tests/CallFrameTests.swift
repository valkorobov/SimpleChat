import AVFoundation
import CoreImage
import WebRTC

private final class FrameRecorder: NSObject, RTCVideoCapturerDelegate {
  private let lock = NSLock()
  private var stamps = [Int64]()

  var received: [Int64] { lock.withLock { stamps } }

  func capturer(_ capturer: RTCVideoCapturer, didCapture frame: RTCVideoFrame) {
    lock.withLock { stamps.append(frame.timeStampNs) }
  }
}

enum CallFrameTests {
  @MainActor static func run() async throws {
    try await cameraGate()
    try compositor()
    try screenAndPiP()
    print("Camera privacy gate, Core Image blur, screen corners and AVKit samples verified")
  }

  private static func frame(_ stamp: Int64) -> RTCVideoFrame {
    let buffer = RTCMutableI420Buffer(width: 66, height: 48)
    memset(buffer.mutableDataY, 130, Int(buffer.strideY * buffer.height))
    memset(buffer.mutableDataU, 56, Int(buffer.strideU * buffer.chromaHeight))
    memset(buffer.mutableDataV, 178, Int(buffer.strideV * buffer.chromaHeight))
    return RTCVideoFrame(buffer: buffer, rotation: ._90, timeStampNs: stamp)
  }

  @MainActor private static func cameraGate() async throws {
    let output = FrameRecorder()
    let started = DispatchSemaphore(value: 0), resume = DispatchSemaphore(value: 0)
    let gate = CameraFrames(destination: output, blur: true) { input in
      if input.timeStampNs == 1 {
        started.signal()
        precondition(resume.wait(timeout: .now() + 2) == .success)
      }
      if input.timeStampNs == 5 { throw CallError.unavailable }
      return frame(input.timeStampNs + 100)
    }
    let capturer = RTCVideoCapturer(delegate: gate)
    func feed(_ stamp: Int64) { gate.capturer(capturer, didCapture: frame(stamp)) }
    var failed = false
    gate.failed = { failed = true }
    feed(1)
    precondition(started.wait(timeout: .now() + 2) == .success)
    gate.reset(switching: true)
    feed(2)
    gate.reset(switching: false)
    feed(3)
    feed(4)
    resume.signal()
    for _ in 0..<100 where output.received.isEmpty { try await Task.sleep(for: .milliseconds(10)) }
    precondition(output.received == [104]) // No stale, raw or queued intermediate frame.
    feed(5)
    for _ in 0..<100 where !failed { try await Task.sleep(for: .milliseconds(10)) }
    precondition(failed)
    gate.reset(blur: false)
    feed(6)
    precondition(output.received == [104]) // A failed pipeline cannot "recover" by sending raw data.

    let plain = CameraFrames(destination: output, blur: false)
    plain.capturer(capturer, didCapture: frame(7))
    plain.stop()
    plain.capturer(capturer, didCapture: frame(8))
    precondition(output.received == [104, 7])
  }

  // The simulator lacks the device segmentation accelerator. Feed a known
  // mask through the real compositor and check both background and subject.
  private static func compositor() throws {
    let pool = CallPixelPool(kCVPixelFormatType_32BGRA)
    guard let input = pool.buffer(width: 256, height: 128) else { throw CallError.unavailable }
    CVPixelBufferLockBaseAddress(input, [])
    for row in 0..<128 {
      let base = CVPixelBufferGetBaseAddress(input)! + row * CVPixelBufferGetBytesPerRow(input)
      let bytes = base.assumingMemoryBound(to: UInt8.self)
      for col in 0..<256 {
        bytes[4 * col] = row < 64 ? 255 : 0
        bytes[4 * col + 1] = col % 128 == 64 ? 255 : 0
        bytes[4 * col + 2] = row < 64 ? 0 : 255
        bytes[4 * col + 3] = 255
      }
    }
    CVPixelBufferUnlockBaseAddress(input, [])
    let frame = RTCVideoFrame(buffer: RTCCVPixelBuffer(pixelBuffer: input), rotation: ._90, timeStampNs: 12345)
    let image = CIImage(cvPixelBuffer: input)
    let mask = CIImage(color: .white).cropped(to: CGRect(x: 0, y: 0, width: 64, height: 64))
      .composited(over: CIImage(color: .black).cropped(to: CGRect(x: 0, y: 0, width: 128, height: 64)))
    let result = try PersonBlur().composite(frame, image: image, mask: mask)
    precondition(result.rotation == frame.rotation && result.timeStampNs == frame.timeStampNs)
    let output = (result.buffer as! RTCCVPixelBuffer).pixelBuffer
    precondition(output !== input)
    CVPixelBufferLockBaseAddress(output, .readOnly)
    defer { CVPixelBufferUnlockBaseAddress(output, .readOnly) }
    let bytes = CVPixelBufferGetBaseAddress(output)!.assumingMemoryBound(to: UInt8.self)
    precondition(bytes[64 * 4 + 1] > 230 && bytes[192 * 4 + 1] < 120)
    precondition(bytes[192 * 4] > 220 && bytes[192 * 4 + 2] < 50)
  }

  private static func screenAndPiP() throws {
    if #unavailable(iOS 27) { precondition(!ScreenShare.available) }
    let pool = CallPixelPool(kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange)
    let pip = PiPFrames()
    for (width, height) in [(720, 1600), (1600, 1200), (1920, 1080)] {
      guard let image = pool.buffer(width: width, height: height) else { throw CallError.unavailable }
      CVPixelBufferLockBaseAddress(image, [])
      let y = CVPixelBufferGetBaseAddressOfPlane(image, 0)!
      let stride = CVPixelBufferGetBytesPerRowOfPlane(image, 0)
      for row in 0..<height {
        let level: Int32 = row < height / 2 ? 40 : 160
        memset(y + row * stride, level, width / 2)
        memset(y + row * stride + width / 2, level + 40, width / 2)
      }
      CVPixelBufferUnlockBaseAddress(image, [])
      let frame = ScreenShare.frame(image, orientation: .right, longSide: 960, timestamp: 12345)
      precondition(max(frame.width, frame.height) == 960 && frame.rotation == ._90)
      precondition(Int(frame.width) * height == Int(frame.height) * width)
      let cv = frame.buffer as! RTCCVPixelBuffer
      precondition(cv.cropWidth == width && cv.cropHeight == height && cv.cropX == 0 && cv.cropY == 0)
      let reduced = cv.toI420()
      precondition(reduced.width == frame.width && reduced.height == frame.height)
      let bottom = Int((reduced.height - 1) * reduced.strideY), right = Int(reduced.width - 1)
      precondition(reduced.dataY[0] == 40 && reduced.dataY[right] == 80)
      precondition(reduced.dataY[bottom] == 160 && reduced.dataY[bottom + right] == 200)
      let native = RTCVideoFrame(buffer: RTCCVPixelBuffer(pixelBuffer: image), rotation: ._0, timeStampNs: 12345)
      let sample = pip.sample(native)
      precondition(sample?.imageBuffer === image)
      precondition(sample?.sampleAttachments[0][.displayImmediately] as? Bool == true)
    }
    guard let nv12 = pip.sample(frame(1))?.imageBuffer else { throw CallError.unavailable }
    precondition(CVPixelBufferLockBaseAddress(nv12, .readOnly) == kCVReturnSuccess)
    defer { CVPixelBufferUnlockBaseAddress(nv12, .readOnly) }
    let y = CVPixelBufferGetBaseAddressOfPlane(nv12, 0)!.assumingMemoryBound(to: UInt8.self)
    let uv = CVPixelBufferGetBaseAddressOfPlane(nv12, 1)!.assumingMemoryBound(to: UInt8.self)
    let last = 23 * CVPixelBufferGetBytesPerRowOfPlane(nv12, 1) + 64
    precondition(y[47 * CVPixelBufferGetBytesPerRowOfPlane(nv12, 0) + 65] == 130)
    precondition(uv[last] == 56 && uv[last + 1] == 178)
  }
}
