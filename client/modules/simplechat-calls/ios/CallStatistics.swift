import Foundation
import WebRTC

// Keep raw RTP identities only as local counter keys. Never serialize the
// stats report, candidate addresses, SDP, track labels or a screen title.
struct CallStatistics {
  struct Sample {
    let time: Double
    let bytes: Double
    let packets: Double?
    let lost: Double?
    let frames: Double?
  }

  private var previous: [String: Sample] = [:]
  private(set) var sent = 0.0
  private(set) var received = 0.0

  mutating func resetStreams() { previous.removeAll() }

  mutating func update(key: String, outbound: Bool, sample: Sample) -> [String: Double] {
    let last = previous.updateValue(sample, forKey: key)
    let delta = sample.bytes - (last?.bytes ?? 0)
    if outbound { sent += delta >= 0 ? delta : sample.bytes }
    else { received += delta >= 0 ? delta : sample.bytes }
    var result = [String: Double]()
    guard let last, sample.time > last.time, delta >= 0 else { return result }
    let elapsed = sample.time - last.time
    result["kbps"] = (delta * 8 / elapsed / 1000).rounded()
    if let frames = sample.frames, let old = last.frames, frames >= old {
      result["fps"] = ((frames - old) / elapsed).rounded()
    }
    if let total = sample.packets, let oldTotal = last.packets,
      let lost = sample.lost, let oldLost = last.lost, lost >= oldLost, total >= oldTotal {
      let missing = lost - oldLost
      let expected = total - oldTotal + (outbound ? 0 : missing)
      if expected > 0 && missing <= expected { result["loss"] = (1000 * missing / expected).rounded() / 10 }
    }
    return result
  }

  mutating func read(_ report: RTCStatisticsReport, network: VideoNetwork) -> [String: Any] {
    var rows = ["audioIn": [String: Any](), "audioOut": [:], "videoIn": [:], "videoOut": [:]]
    for (key, item) in report.statistics where item.type == "inbound-rtp" || item.type == "outbound-rtp" {
      let values = item.values
      guard let kind = values["kind"] as? String, kind == "audio" || kind == "video" else { continue }
      let outbound = item.type == "outbound-rtp"
      let name = kind + (outbound ? "Out" : "In")
      let suffix = outbound ? "Sent" : "Received"
      let feedback = (values["remoteId"] as? String).flatMap { report.statistics[$0] }
      guard let bytes = values["bytes" + suffix] as? Double else { continue }
      let sample = Sample(time: item.timestamp_us / 1_000_000, bytes: bytes,
        packets: values["packets" + suffix] as? Double,
        lost: (outbound ? feedback?.values : values)?["packetsLost"] as? Double,
        frames: values[outbound ? "framesEncoded" : "framesDecoded"] as? Double)
      let counter = [key, name, (values["ssrc"] as? NSNumber)?.stringValue ?? ""].joined(separator: ":")
      let delta = update(key: counter, outbound: outbound, sample: sample)
      // Some engines retain the old SSRC after a camera switch. Include it
      // in the cumulative total, but present only the active stream.
      if let rate = rows[name]?["kbps"] as? Double, rate > (delta["kbps"] ?? 0) { continue }
      var row: [String: Any] = delta
      if let codec = values["codecId"] as? String,
        let mime = report.statistics[codec]?.values["mimeType"] as? String {
        row["codec"] = mime.split(separator: "/").last.map(String.init)
      }
      if kind == "video" {
        row["width"] = values["frameWidth"] as? Int
        row["height"] = values["frameHeight"] as? Int
        if let fps = values["framesPerSecond"] as? Double { row["fps"] = fps.rounded() }
      }
      rows[name] = row
    }
    var result: [String: Any] = rows
    result["sent"] = sent
    result["received"] = received
    result["route"] = network.route
    result["rtt"] = network.rtt.map { ($0 * 1000).rounded() }
    return result
  }
}
