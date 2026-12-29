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

struct VideoProfile: Equatable {
  let width: Int
  let height: Int
  let fps: Int
  let screenFPS: Int
  let bitrate: Int

  // At low rates preserve text detail by reducing screen FPS before size.
  var screenSide: Int { height == 360 ? 854 : max(1280, width) }
  var screenShortSide: Int { height <= 480 ? screenSide : height }

  // Fit the whole source into the landscape or portrait bounding box. Keep
  // even sizes for I420/NV12 and never enlarge a smaller source.
  func fit(width w: Int, height h: Int, screen: Bool = false) -> (width: Int32, height: Int32) {
    let scale = min(1, Double(screen ? screenSide : width) / Double(max(w, h)),
      Double(screen ? screenShortSide : height) / Double(min(w, h)))
    func fit(_ value: Int) -> Int32 { max(2, Int32(Double(value) * scale) & ~1) }
    return (fit(w), fit(h))
  }
}

struct VideoQuality {
  static let profiles = [
    VideoProfile(width: 3840, height: 2160, fps: 120, screenFPS: 120, bitrate: 50_000_000),
    VideoProfile(width: 2560, height: 1440, fps: 60, screenFPS: 60, bitrate: 16_000_000),
    VideoProfile(width: 1920, height: 1080, fps: 60, screenFPS: 60, bitrate: 6_000_000),
    VideoProfile(width: 1280, height: 720, fps: 30, screenFPS: 15, bitrate: 1_500_000),
    VideoProfile(width: 854, height: 480, fps: 24, screenFPS: 10, bitrate: 750_000),
    VideoProfile(width: 640, height: 360, fps: 15, screenFPS: 6, bitrate: 360_000),
  ]
  private var congestion = 0
  private var relay = false
  var manual = VideoLimit.auto
  var remote = VideoLimit.auto
  var saving = false
  var compactScreen = false
  var sourceLevel = 0
  private var ceiling: Int {
    max(manual.level, remote.level, sourceLevel, saving || compactScreen ? VideoLimit.low.level : 0)
  }
  var level: Int { max(congestion, ceiling) }
  private var bad = 0
  private var good = 0
  var paused: Bool { level == Self.profiles.count }
  var profile: VideoProfile { Self.profiles[min(level, Self.profiles.count - 1)] }

  init(relay: Bool = false) { self.relay = relay }

  var reason: String {
    if paused { return "На паузе · слабая связь" }
    if compactScreen { return "До 640 пикс. · совместимость" }
    let size = "\(profile.height)p"
    if level > ceiling { return size + " · слабая связь" }
    if saving { return size + " · экономия трафика" }
    if level > 0 && remote.level == level { return size + " · по просьбе собеседника" }
    if manual != .auto && manual.level == level { return size + " · ваш выбор" }
    if relay { return size + " · через TURN" }
    return size + " · автоматически"
  }

  mutating func update(_ sample: VideoNetwork, transmitting: Bool = true,
                       camera: CameraMode? = nil, screen: (width: Int, height: Int)? = nil) -> Bool {
    let previous = reason
    if sample.route != "unknown" { relay = sample.route == "relay" }
    guard transmitting else { return previous != reason }
    let available = sample.available ?? .infinity
    // The top rate is an upper bound for 4K/120. A 1080p/120 camera or a
    // smaller display needs less bandwidth and should retain its high FPS.
    func demand(_ tier: Int) -> Double {
      let profile = Self.profiles[tier]
      let width = camera?.width ?? screen?.width ?? profile.width
      let height = camera?.height ?? screen?.height ?? profile.height
      let size = profile.fit(width: width, height: height, screen: screen != nil)
      let pixels = min(profile.width * profile.height, Int(size.width) * Int(size.height))
      let fps = screen == nil ? profile.fps : profile.screenFPS
      let fraction = Double(pixels * min(fps, camera?.fps ?? fps)) / Double(profile.width * profile.height * fps)
      return max(360_000, Double(profile.bitrate) * fraction)
    }
    func affordable(_ tier: Int) -> Bool {
      available >= demand(tier) * 0.55 + 64_000
    }
    let congested = (sample.loss ?? 0) > 0.08 || (sample.rtt ?? 0) > 0.65
      || (!paused && !affordable(level))
    let stable = !congested && (sample.loss != nil || sample.rtt != nil)
      && (sample.loss ?? 0) < 0.03 && (sample.rtt ?? 0) < 0.4
      && (paused ? affordable(level - 1) : level == ceiling || available > demand(level - 1) * 0.85)
    bad = congested ? bad + 1 : 0
    good = stable ? good + 1 : 0
    if bad == 3 && !paused {
      // Avoid spending three more samples at every unaffordable tier.
      congestion = level + 1
      while congestion < Self.profiles.count - 1 && !affordable(congestion) { congestion += 1 }
    }
    if good == 5 { congestion = congestion > ceiling + 1 ? congestion - 1 : 0 }
    if bad == 3 || good == 5 { bad = 0; good = 0 }
    return previous != reason
  }

  func apply(to sender: RTCRtpSender, input: VideoInput, screen: Bool) {
    guard !paused else { return }
    let fps = screen ? profile.screenFPS : profile.fps
    if screen {
      (input as? ScreenShare)?.constrain(longSide: compactScreen ? 640 : profile.screenSide,
        shortSide: profile.screenShortSide, fps: fps)
    } else if let camera = input as? CallCamera {
      camera.constrain(profile)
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
