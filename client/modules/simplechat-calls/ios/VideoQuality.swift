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
  private var congestion = 0
  private var relay = false
  var manual = VideoLimit.auto
  var remote = VideoLimit.auto
  var saving = false
  var compactScreen = false
  private var ceiling: Int { max(manual.level, remote.level, saving ? 2 : 0, relay ? 1 : 0) }
  var level: Int { max(congestion, ceiling) }
  private var bad = 0
  private var good = 0
  var paused: Bool { level == Self.profiles.count }

  init(relay: Bool = false) { self.relay = relay }

  var reason: String {
    if paused { return "На паузе · слабая связь" }
    if compactScreen { return "До 640 пикс. · совместимость" }
    let size = "\(Self.profiles[level].height)p"
    if level > ceiling { return size + " · слабая связь" }
    if saving { return size + " · экономия трафика" }
    if level > 0 && remote.level == level { return size + " · по просьбе собеседника" }
    if relay && level == 1 { return size + " · через TURN" }
    return size + (manual == .auto ? " · автоматически" : " · ваш выбор")
  }

  mutating func update(_ sample: VideoNetwork, transmitting: Bool = true) -> Bool {
    let previous = reason
    if sample.route != "unknown" { relay = sample.route == "relay" }
    guard transmitting else { return previous != reason }
    let available = sample.available ?? .infinity
    let congested = (sample.loss ?? 0) > 0.08 || (sample.rtt ?? 0) > 0.65
      || (!paused && available < Double(Self.profiles[level].bitrate) * 0.55 + 64_000)
    let stable = !congested && (sample.loss ?? 0) < 0.03 && (sample.rtt ?? 1) < 0.4
      && (paused || level == 0 || available > Double(Self.profiles[level - 1].bitrate) * 0.85)
    bad = congested ? bad + 1 : 0
    good = stable ? good + 1 : 0
    if bad == 3 { congestion = min(level + 1, Self.profiles.count) }
    if good == 5 { congestion = max(congestion - 1, 0) }
    if bad == 3 || good == 5 || previous != reason { bad = 0; good = 0 }
    return previous != reason
  }

  func apply(to sender: RTCRtpSender, input: VideoInput, screen: Bool) {
    guard !paused else { return }
    let profile = Self.profiles[level]
    let fps = screen ? (compactScreen ? 6 : [15, 10, 6][level]) : profile.fps
    if screen {
      // Unlike adaptOutputFormat, this keeps all four corners of a 4:3 iPad
      // or a portrait display. First reduce FPS, then scale on weak links.
      let longSide = compactScreen ? 640 : level < 2 ? 1280 : 854
      (input as? ScreenShare)?.constrain(longSide: longSide, fps: fps)
    } else {
      input.source.adaptOutputFormat(toWidth: Int32(profile.width), height: Int32(profile.height), fps: Int32(fps))
    }
    let parameters = sender.parameters
    for encoding in parameters.encodings {
      encoding.maxBitrateBps = NSNumber(value: profile.bitrate)
      encoding.maxFramerate = NSNumber(value: fps)
    }
    sender.parameters = parameters
  }
}
