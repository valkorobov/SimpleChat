import AVFoundation
import UIKit

// Only main-queue calls from ChatInteractionsModule own the audio session.
// A call takes priority even when React is suspended or waiting on permission.
final class VoiceAudio: NSObject {
  private let session = AVAudioSession.sharedInstance()
  private var recorder: AVAudioRecorder?
  private var player: AVAudioPlayer?
  private var owner: String?
  private var duration = 0.0
  private var active = false
  private let directory = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0]
    .appendingPathComponent("VoiceMessages", isDirectory: true)

  override init() {
    super.init()
    let center = NotificationCenter.default
    for event in [UIApplication.didEnterBackgroundNotification,
                  Notification.Name("SimpleChatCallWillStart")] {
      center.addObserver(self, selector: #selector(interrupt), name: event, object: nil)
    }
    center.addObserver(self, selector: #selector(changed(_:)), name: AVAudioSession.interruptionNotification, object: nil)
    center.addObserver(self, selector: #selector(changed(_:)), name: AVAudioSession.routeChangeNotification, object: nil)
    try? FileManager.default.removeItem(at: directory)
  }

  @objc private func changed(_ note: Notification) {
    if note.name == AVAudioSession.interruptionNotification {
      guard note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt == AVAudioSession.InterruptionType.began.rawValue else { return }
    } else {
      guard note.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt == AVAudioSession.RouteChangeReason.oldDeviceUnavailable.rawValue else { return }
    }
    DispatchQueue.main.async { [weak self] in self?.interrupt() }
  }

  @objc private func interrupt() {
    if let recorder, recorder.isRecording {
      duration = recorder.currentTime
      recorder.stop()
    }
    player?.stop()
    if active {
      active = false
      try? session.setActive(false, options: .notifyOthersOnDeactivation)
    }
  }

  func clear(_ id: String) {
    guard owner == id else { return }
    interrupt()
    if let url = recorder?.url { try? FileManager.default.removeItem(at: url) }
    recorder = nil
    player = nil
    owner = nil
  }

  func path() throws -> URL {
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
      attributes: [.protectionKey: FileProtectionType.complete])
    return directory.appendingPathComponent(UUID().uuidString + ".m4a")
  }

  func begin(_ id: String, source: String?) throws {
    guard UIApplication.shared.applicationState == .active, owner == nil else { throw Failure.unavailable }
    owner = id
    duration = 0
    do {
      if let source {
        guard let url = URL(string: source), url.isFileURL,
              url.deletingLastPathComponent().standardizedFileURL.path == directory.standardizedFileURL.path
        else { throw Failure.unavailable }
        player = try AVAudioPlayer(contentsOf: url)
        player?.prepareToPlay()
      } else {
        try session.setCategory(.playAndRecord, mode: .default, options: [.defaultToSpeaker, .allowBluetoothHFP])
        try session.setActive(true)
        active = true
        let url = try path()
        let input = try AVAudioRecorder(url: url, settings: [
          AVFormatIDKey: kAudioFormatMPEG4AAC, AVSampleRateKey: 24000,
          AVNumberOfChannelsKey: 1, AVEncoderBitRateKey: 48000
        ])
        recorder = input
        input.isMeteringEnabled = true
        guard input.record(forDuration: 299.9) else { throw Failure.unavailable }
        try FileManager.default.setAttributes([.protectionKey: FileProtectionType.complete], ofItemAtPath: url.path)
      }
    } catch {
      clear(id)
      throw error
    }
  }

  func finish(_ id: String) throws -> [String: Any] {
    guard id == owner, let input = recorder else { throw Failure.unavailable }
    interrupt()
    let url = input.url
    defer { recorder = nil; owner = nil }
    let size = (try? url.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0
    return ["uri": url.absoluteString, "size": size, "duration": duration]
  }

  func status(_ id: String) -> [String: Double] {
    guard id == owner else { return [:] }
    if let input = recorder {
      input.updateMeters()
      if input.isRecording { duration = input.currentTime }
      return ["time": duration, "level": pow(10, Double(input.peakPower(forChannel: 0)) / 20),
              "running": input.isRecording ? 1 : 0]
    }
    guard let output = player else { return [:] }
    return ["time": output.currentTime, "running": output.isPlaying ? 1 : 0]
  }

  func control(_ id: String, play: Bool, position: Double) throws {
    guard id == owner, let output = player else { throw Failure.unavailable }
    if position >= 0 { output.currentTime = min(position, output.duration) }
    if play {
      guard UIApplication.shared.applicationState == .active else { throw Failure.unavailable }
      try session.setCategory(.playback, mode: .spokenAudio)
      try session.setActive(true)
      active = true
      guard output.play() else { throw Failure.unavailable }
    } else {
      output.pause()
      if active {
        active = false
        try? session.setActive(false, options: .notifyOthersOnDeactivation)
      }
    }
  }

  enum Failure: Error { case unavailable }
}
