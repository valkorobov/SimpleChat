import Foundation

func sample(_ name: String) throws -> Data {
  try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1]).appendingPathComponent(name + ".m4a"))
}

let short = try sample("short")
let long = try sample("long")
let stereo = try sample("stereo")
for (audio, seconds) in [(short, 1.0), (long, 300.0)] {
  let pcm = try VoicePCM.decode(audio, duration: seconds, cancelled: { false })
  precondition(abs(Double(pcm.count) / 16_000 - seconds) < 0.1)
  precondition(pcm.allSatisfy(\.isFinite) && pcm.contains { abs($0) > 0.01 })
}
for (audio, seconds) in [(long, 1.0), (short, 300.0), (stereo, 1.0), (short.prefix(12), 1.0),
                         (short, Double.nan), (long, 301.0), (Data(count: 4 << 20), 1.0)] {
  do {
    _ = try VoicePCM.decode(audio, duration: seconds, cancelled: { false })
    fatalError("Expected decoder to reject invalid input")
  } catch VoicePCM.Failure.invalid {}
}
var chunks = 0
do {
  _ = try VoicePCM.decode(long, duration: 300) {
    chunks += 1
    return chunks > 2
  }
  fatalError("Expected cancellation")
} catch is CancellationError {}
print("VoicePCM OK")
