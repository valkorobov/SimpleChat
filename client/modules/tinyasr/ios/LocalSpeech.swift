#if SIMPLECHAT_LOCAL_ASR
import Foundation
import os
import SimpleChatASR

final class LocalSpeech: @unchecked Sendable {
  private static let resources = Bundle.main.url(forResource: "SimpleChatASRResources", withExtension: "bundle")
    .flatMap { Bundle(url: $0) }
  private let queue = DispatchQueue(label: "SimpleChat.TinyASR", qos: .utility)
  private let lock = NSLock()
  private var active: Int?

  private static var canSpendPower: Bool {
    let info = ProcessInfo.processInfo
    return !info.isLowPowerModeEnabled && (info.thermalState == .nominal || info.thermalState == .fair)
  }

  static func supports(_ duration: Double) -> Bool {
    guard (1...300).contains(duration), resources != nil, canSpendPower,
          ProcessInfo.processInfo.physicalMemory >= 3 * 1024 * 1024 * 1024 else { return false }
    #if targetEnvironment(simulator)
    return true // iOS process limits aren't reported on the simulator.
    #else
    return os_proc_available_memory() >= 320 * 1024 * 1024
    #endif
  }

  func cancel(_ id: Int? = nil) {
    lock.withLock {
      if id == nil || id == active { active = nil }
    }
  }

  func start(id: Int, data: Data, duration: Double, completion: @escaping @Sendable (String?) -> Void) {
    guard Self.supports(duration), data.count < (4 << 20) else { return completion(nil) }
    lock.withLock { active = id }
    queue.async {
      let text = try? autoreleasepool { try self.recognize(id: id, data: data, duration: duration) }
      let accepted = self.lock.withLock {
        guard self.active == id else { return false }
        self.active = nil
        return true
      }
      completion(accepted ? text : nil)
    }
  }

  // Scope the mapped weights and engine to the operation, so a client reading
  // messages after transcription doesn't retain the model in memory.
  private static func load() throws -> UnsafeMutableRawPointer {
    guard let modelURL = resources?.url(forResource: "model", withExtension: "tzf"),
          let vadURL = resources?.url(forResource: "vad", withExtension: "onnx") else { throw VoicePCM.Failure.invalid }
    let model = try Data(contentsOf: modelURL, options: .mappedIfSafe)
    let vad = try Data(contentsOf: vadURL, options: .mappedIfSafe)
    let engine = model.withUnsafeBytes { bytes in
      vad.withUnsafeBytes { speech in
        sc_load(bytes.bindMemory(to: UInt8.self).baseAddress, UInt32(bytes.count),
                speech.bindMemory(to: UInt8.self).baseAddress, UInt32(speech.count))
      }
    }
    guard let engine else { throw VoicePCM.Failure.invalid }
    return engine
  }

  private func recognize(id: Int, data: Data, duration: Double) throws -> String {
    let stopped = { self.lock.withLock { self.active != id } }
    guard !stopped(), Self.supports(duration) else { throw CancellationError() }
    let samples = try VoicePCM.decode(data, duration: duration, cancelled: stopped)
    guard !stopped(), Self.supports(duration) else { throw CancellationError() }
    let engine = try Self.load()
    defer { sc_drop(engine) }

    let capacity = 64 * 1024
    var buffer = [UInt8](repeating: 0, count: capacity)
    // Rust borrows the callback only during sc_run and checks it between chunks.
    let deadline = DispatchTime.now() + 10 + duration / 2
    var cancel = { stopped() || DispatchTime.now() >= deadline || !Self.canSpendPower }
    let length = withUnsafeMutablePointer(to: &cancel) { context in
      sc_run(engine, samples, UInt32(samples.count), &buffer, UInt32(capacity), { ptr in
        guard let ptr else { return 1 }
        let cancelled = ptr.assumingMemoryBound(to: (() -> Bool).self).pointee
        return cancelled() ? 1 : 0
      }, context)
    }
    guard (0...Int32(capacity)).contains(length),
          let text = String(bytes: buffer.prefix(Int(length)), encoding: .utf8) else { throw VoicePCM.Failure.invalid }
    return text
  }
}
#endif
