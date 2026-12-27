import AVFoundation
import WebRTC

// Both preview and sender use this one source. A second capture source or a
// frame processor can be substituted here without changing the negotiation.
protocol VideoInput: AnyObject {
  var track: RTCVideoTrack { get }
  var source: RTCVideoSource { get }
  var front: Bool { get }
  func stop()
}

final class CallCamera: VideoInput {
  let track: RTCVideoTrack
  let source: RTCVideoSource
  private let capture: RTCCameraVideoCapturer
  private(set) var front = true
  private var running = false
  private var switching = false
  private var observers = [NSObjectProtocol]()
  private let changed: (CallCamera, String?) -> Void

  static var available: Bool {
    !RTCCameraVideoCapturer.captureDevices().isEmpty
  }

  init(changed: @escaping (CallCamera, String?) -> Void) {
    self.changed = changed
    source = CallPeer.factory.videoSource()
    track = CallPeer.factory.videoTrack(with: source, trackId: UUID().wire)
    capture = RTCCameraVideoCapturer(delegate: source)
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

  func start(front: Bool) -> Bool {
    if switching { return true }
    let devices = RTCCameraVideoCapturer.captureDevices()
    guard let device = devices.first(where: { $0.position == (front ? .front : .back) })
      ?? (running ? nil : devices.first) else { return false }
    let preferred = capture.preferredOutputPixelFormat()
    func score(_ format: AVCaptureDevice.Format) -> Int32 {
      let size = CMVideoFormatDescriptionGetDimensions(format.formatDescription)
      let penalty: Int32 = CMFormatDescriptionGetMediaSubType(format.formatDescription) == preferred ? 0 : 1
      return abs(size.width - 1280) + abs(size.height - 720) + penalty
    }
    guard let format = RTCCameraVideoCapturer.supportedFormats(for: device)
      .filter({ $0.videoSupportedFrameRateRanges.contains { $0.minFrameRate <= 30 && $0.maxFrameRate >= 30 } })
      .min(by: { score($0) < score($1) }) else { return false }
    switching = true
    running = true
    capture.startCapture(with: device, format: format, fps: 30) { [weak self] error in
      DispatchQueue.main.async {
        guard let self, self.running else { return }
        self.switching = false
        self.front = device.position == .front
        self.changed(self, error == nil ? nil : "Не удалось включить камеру. Разговор продолжается голосом.")
      }
    }
    return true
  }

  func stop() {
    track.isEnabled = false
    for observer in observers { NotificationCenter.default.removeObserver(observer) }
    observers.removeAll()
    guard running else { return }
    running = false
    capture.stopCapture()
  }

  deinit { stop() }
}
