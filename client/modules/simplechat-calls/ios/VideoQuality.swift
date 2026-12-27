import Foundation
import WebRTC

// WebRTC still controls congestion. These are ceilings for the local sender.
// The selected route can change during an ICE restart or network handover.
struct VideoNetwork {
  var route = "unknown"
  var rtt: Double?
  var loss: Double?
  var available: Double?

  static func read(_ report: RTCStatisticsReport, paused: Bool = false) -> Self {
    var sample = Self()
    let items = report.statistics
    for item in items.values {
      let fields = item.values
      if item.type == "transport", let key = fields["selectedCandidatePairId"] as? String,
        let pair = items[key] {
        sample.rtt = pair.values["currentRoundTripTime"] as? Double ?? sample.rtt
        sample.available = pair.values["availableOutgoingBitrate"] as? Double
        let types = ["localCandidateId", "remoteCandidateId"].compactMap { key -> String? in
          guard let id = pair.values[key] as? String else { return nil }
          return items[id]?.values["candidateType"] as? String
        }
        if types.contains("relay") { sample.route = "relay" }
        else if types.count == 2, sample.route == "unknown" { sample.route = "direct" }
      }
      if item.type == "remote-inbound-rtp" {
        // Paused senders no longer receive fresh RTCP feedback for video.
        if paused && fields["kind"] as? String == "video" { continue }
        if let loss = fields["fractionLost"] as? Double { sample.loss = max(sample.loss ?? 0, loss) }
        if let rtt = fields["roundTripTime"] as? Double { sample.rtt = max(sample.rtt ?? 0, rtt) }
      }
    }
    return sample
  }
}

struct VideoQuality {
  private static let profiles = [
    (width: 1280, height: 720, fps: 30, bitrate: 1_500_000),
    (width: 854, height: 480, fps: 24, bitrate: 750_000),
    (width: 640, height: 360, fps: 15, bitrate: 360_000),
  ]
  private(set) var level = 0
  private var bad = 0
  private var good = 0
  var paused: Bool { level == Self.profiles.count }

  init(relay: Bool = false) { level = relay ? 1 : 0 }

  mutating func update(_ sample: VideoNetwork) -> Bool {
    let previous = level
    let best = sample.route == "relay" ? 1 : 0
    level = max(level, best)
    let available = sample.available ?? .infinity
    let congested = (sample.loss ?? 0) > 0.08 || (sample.rtt ?? 0) > 0.65
      || (!paused && available < Double(Self.profiles[level].bitrate) * 0.55 + 64_000)
    let stable = !congested && (sample.loss ?? 0) < 0.03 && (sample.rtt ?? 1) < 0.4
      && (paused || level == 0 || available > Double(Self.profiles[level - 1].bitrate) * 0.85)
    bad = congested ? bad + 1 : 0
    good = stable ? good + 1 : 0
    if bad == 3 { level = min(level + 1, Self.profiles.count) }
    if good == 5 { level = max(level - 1, best) }
    if bad == 3 || good == 5 || previous != level { bad = 0; good = 0 }
    return previous != level
  }

  func apply(to sender: RTCRtpSender, source: RTCVideoSource) {
    guard !paused else { return }
    let profile = Self.profiles[level]
    source.adaptOutputFormat(toWidth: Int32(profile.width), height: Int32(profile.height), fps: Int32(profile.fps))
    let parameters = sender.parameters
    for encoding in parameters.encodings {
      encoding.maxBitrateBps = NSNumber(value: profile.bitrate)
      encoding.maxFramerate = NSNumber(value: profile.fps)
    }
    sender.parameters = parameters
  }
}
