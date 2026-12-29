import Foundation

enum VideoLimit: String {
  case auto, quadHD = "1440p", fullHD = "1080p", hd = "720p", medium = "480p", low = "360p"

  var level: Int {
    switch self {
    case .auto: return 0
    case .quadHD: return 1
    case .fullHD: return 2
    case .hd: return 3
    case .medium: return 4
    case .low: return 5
    }
  }

  // media_v2 predates the higher local capture presets.
  var receiveLimit: Self {
    self == .medium || self == .low ? self : .auto
  }
}

enum VideoSavings: String {
  case off, mobile, always

  func active(cellular: Bool, expensive: Bool, constrained: Bool) -> Bool {
    self == .always || (self == .mobile && (cellular || expensive || constrained))
  }
}

enum CallSource: String {
  case none, camera, screen
}

// Both formats represent complete snapshots. A missing reply does not grant
// permission, and a receive limit is independent of either source's state.
struct CallMediaState: Equatable {
  let generation: Int
  let source: CallSource
  let state: String
  let request: String?
  let reply: String?
  let receive: Bool
  let limit: VideoLimit

  func frame(v2: Bool) -> [String: Any] {
    var payload: [String: Any] = [
      "type": v2 ? "media_v2" : "media", "generation": generation,
      "request_id": request ?? NSNull() as Any, "reply_to": reply ?? NSNull() as Any, "receive": receive,
    ]
    if v2 {
      payload["source"] = source.rawValue
      payload["state"] = state
      payload["receive_limit"] = limit.receiveLimit.rawValue
    } else {
      payload["camera"] = state
    }
    return payload
  }

  static func parse(_ frame: [String: Any], v2: Bool) -> Self? {
    guard frame["type"] as? String == (v2 ? "media_v2" : "media"),
      let raw = frame["generation"] as? NSNumber, CFGetTypeID(raw) != CFBooleanGetTypeID(),
      let version = frame["generation"] as? Int, version > 0,
      let state = frame[v2 ? "state" : "camera"] as? String, ["requested", "off", "on", "paused"].contains(state),
      let receive = frame["receive"] as? NSNumber, CFGetTypeID(receive) == CFBooleanGetTypeID() else { return nil }
    let source: CallSource
    let limit: VideoLimit
    if v2 {
      guard frame.count == 8,
        let rawSource = frame["source"] as? String, let input = CallSource(rawValue: rawSource),
        let rawLimit = frame["receive_limit"] as? String, let cap = VideoLimit(rawValue: rawLimit),
        cap == cap.receiveLimit,
        frame["request_id"] != nil, frame["reply_to"] != nil,
        (input == .none) == (state == "off") else { return nil }
      source = input
      limit = cap
    } else {
      source = state == "off" ? .none : .camera
      limit = .auto
    }
    for key in ["request_id", "reply_to"] {
      if let value = frame[key], !(value is NSNull) {
        guard let id = value as? String, id.count == 36, UUID(uuidString: id) != nil else { return nil }
      }
    }
    let request = frame["request_id"] as? String
    let reply = frame["reply_to"] as? String
    guard (source == .none) == (request == nil), !receive.boolValue || reply != nil else { return nil }
    return Self(generation: version, source: source, state: state, request: request,
      reply: reply, receive: receive.boolValue, limit: limit)
  }
}
