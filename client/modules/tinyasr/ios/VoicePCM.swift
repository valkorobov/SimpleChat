import AudioToolbox
import Foundation

// Only Media's normalized AAC/M4A is accepted. AudioToolbox reads directly
// from the bridge's copy, without a temp file or an AVAudioSession.
enum VoicePCM {
  enum Failure: Error { case invalid }

  static func decode(_ data: Data, duration: Double, cancelled: () -> Bool) throws -> [Float] {
    guard (1...300).contains(duration), (12..<(4 << 20)).contains(data.count),
          data.dropFirst(4).prefix(4).elementsEqual("ftyp".utf8) else { throw Failure.invalid }

    return try data.withUnsafeBytes { (bytes: UnsafeRawBufferPointer) in
      var source = bytes
      return try withUnsafeMutablePointer(to: &source) { pointer in
        var opened: AudioFileID?
        let status = AudioFileOpenWithCallbacks(pointer, { context, offset, requested, target, actual in
          let src = context.assumingMemoryBound(to: UnsafeRawBufferPointer.self).pointee
          actual.pointee = 0
          guard offset >= 0 else { return kAudioFilePositionError }
          guard offset < src.count, let base = src.baseAddress else { return noErr }
          let count = min(Int(requested), src.count - Int(offset))
          target.copyMemory(from: base.advanced(by: Int(offset)), byteCount: count)
          actual.pointee = UInt32(count)
          return noErr
        }, nil, { context in
          Int64(context.assumingMemoryBound(to: UnsafeRawBufferPointer.self).pointee.count)
        }, nil, kAudioFileM4AType, &opened)
        guard status == noErr, let file = opened else { throw Failure.invalid }
        defer { AudioFileClose(file) }

        var stream: ExtAudioFileRef?
        guard ExtAudioFileWrapAudioFileID(file, false, &stream) == noErr,
              let decoder = stream else { throw Failure.invalid }
        defer { ExtAudioFileDispose(decoder) }
        return try read(decoder, duration: duration, cancelled: cancelled)
      }
    }
  }

  private static func read(_ decoder: ExtAudioFileRef, duration: Double,
                           cancelled: () -> Bool) throws -> [Float] {
    var input = AudioStreamBasicDescription()
    var size = UInt32(MemoryLayout.size(ofValue: input))
    guard ExtAudioFileGetProperty(decoder, kExtAudioFileProperty_FileDataFormat, &size, &input) == noErr,
          input.mFormatID == kAudioFormatMPEG4AAC, input.mSampleRate == 24_000,
          input.mChannelsPerFrame == 1 else { throw Failure.invalid }

    var output = AudioStreamBasicDescription(mSampleRate: 16_000, mFormatID: kAudioFormatLinearPCM,
      mFormatFlags: kAudioFormatFlagsNativeFloatPacked, mBytesPerPacket: 4, mFramesPerPacket: 1,
      mBytesPerFrame: 4, mChannelsPerFrame: 1, mBitsPerChannel: 32, mReserved: 0)
    guard ExtAudioFileSetProperty(decoder, kExtAudioFileProperty_ClientDataFormat,
                                  UInt32(MemoryLayout.size(ofValue: output)), &output) == noErr
    else { throw Failure.invalid }

    // Allow AAC frame padding but bound actual decoded data before passing it to Rust.
    let capacity = Int((duration + 0.25) * 16_000) + 1
    var samples = [Float](repeating: 0, count: capacity)
    var used = 0
    try samples.withUnsafeMutableBytes { bytes in
      while used < capacity {
        if cancelled() { throw CancellationError() }
        var frames = UInt32(min(capacity - used, 8192))
        let buffer = AudioBuffer(mNumberChannels: 1, mDataByteSize: frames * 4,
                                 mData: bytes.baseAddress?.advanced(by: used * 4))
        var list = AudioBufferList(mNumberBuffers: 1, mBuffers: buffer)
        guard ExtAudioFileRead(decoder, &frames, &list) == noErr else { throw Failure.invalid }
        if frames == 0 { break }
        used += Int(frames)
      }
    }
    guard used < capacity, used >= Int((duration - 0.25) * 16_000) else { throw Failure.invalid }
    samples.removeLast(capacity - used)
    return samples
  }
}
