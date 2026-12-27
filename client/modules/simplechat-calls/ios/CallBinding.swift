import Foundation
import Security

enum CallError: Error {
  case invalidSession, keychain, unavailable, invalidResponse, disconnected, expired
}

extension UUID {
  var wire: String { uuidString.lowercased() }
}

extension Data {
  var hex: String { map { String(format: "%02x", $0) }.joined() }
}

enum CallInvitation {
  // Let the server decide when the clock difference is small or the push
  // lacks a readable timestamp. Never start a call for a clearly late push.
  static func expired(_ value: String?, now: Date = Date()) -> Bool {
    guard let value else { return false }
    let style = Date.ISO8601FormatStyle(includingFractionalSeconds: value.contains("."))
    guard let deadline = try? style.parse(value) else { return false }
    return now.timeIntervalSince(deadline) > 3
  }
}

// Only calls can use this credential. Never read or duplicate the app's
// WHEN_UNLOCKED refresh token, encryption key or notification preview key.
struct CallBinding: Codable, Equatable {
  let origin: String
  let session: UUID
  let endpoint: UUID
  let secret: String

  static func valid(_ origin: String) -> Bool {
    guard let url = URLComponents(string: origin) else { return false }
    return url.scheme == "https" && url.host?.isEmpty == false && url.path.isEmpty
      && url.user == nil && url.password == nil && url.query == nil && url.fragment == nil
  }

  static func create(origin: String, session: UUID) throws -> Self {
    guard valid(origin) else { throw CallError.invalidSession }
    var bytes = [UInt8](repeating: 0, count: 32)
    guard SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) == errSecSuccess else {
      throw CallError.keychain
    }
    return Self(origin: origin, session: session, endpoint: UUID(), secret: Data(bytes).hex)
  }

  // Restrict both writes and lookups to the host app. A binding from the
  // notification extension's shared group must never supply a trusted origin.
  private static func query() throws -> [String: Any] {
    guard let group = Bundle.main.object(forInfoDictionaryKey: "SimpleChatCallsAccessGroup") as? String,
      !group.isEmpty else { throw CallError.keychain }
    return [
      kSecClass as String: kSecClassGenericPassword,
      kSecAttrAccessGroup as String: group,
      kSecAttrService as String: "SimpleChat.Calls",
      kSecAttrAccount as String: "v1",
    ]
  }

  static func load() throws -> Self? {
    var search = try query()
    search[kSecReturnData as String] = true
    var value: CFTypeRef?
    let status = SecItemCopyMatching(search as CFDictionary, &value)
    if status == errSecItemNotFound { return nil }
    guard status == errSecSuccess, let bytes = value as? Data else { throw CallError.keychain }
    let item = try JSONDecoder().decode(Self.self, from: bytes)
    guard valid(item.origin) else { throw CallError.invalidSession }
    return item
  }

  func save() throws {
    var item = try Self.query()
    item[kSecValueData as String] = try JSONEncoder().encode(self)
    item[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
    guard SecItemAdd(item as CFDictionary, nil) == errSecSuccess else { throw CallError.keychain }
  }

  static func erase() throws {
    let code = SecItemDelete(try query() as CFDictionary)
    guard code == errSecSuccess || code == errSecItemNotFound else { throw CallError.keychain }
  }
}

// A call's HTTP and WebSocket traffic has no cookies, refresh token or access
// to the chat cache. The URL can only be constructed from the local binding.
struct CallRequests {
  let binding: CallBinding
  let id: UUID

  enum Action: String { case accept, decline, end, ticket }

  func request(_ action: Action? = nil, requestID: UUID = UUID(), answerVideo: Bool = false) throws -> URLRequest {
    let suffix = action.map { "/" + $0.rawValue } ?? ""
    guard let url = URL(string: binding.origin + "/v1/calls/" + id.wire + suffix) else {
      throw CallError.invalidSession
    }
    var request = URLRequest(url: url, timeoutInterval: 3)
    request.setValue("ios", forHTTPHeaderField: "X-SimpleChat-Client")
    request.setValue("Call \(binding.session.wire):\(binding.secret)", forHTTPHeaderField: "Authorization")
    if let action {
      request.httpMethod = "POST"
      if action == .accept {
        request.setValue("1", forHTTPHeaderField: "X-Call-Video")
        if answerVideo { request.setValue("video", forHTTPHeaderField: "X-Call-Answer") }
      }
      var body = ["endpoint_id": binding.endpoint.wire]
      if action != .ticket { body["request_id"] = requestID.wire }
      request.setValue("application/json", forHTTPHeaderField: "Content-Type")
      request.httpBody = try JSONSerialization.data(withJSONObject: body)
    } else {
      request.setValue(binding.endpoint.wire, forHTTPHeaderField: "X-Call-Endpoint")
    }
    return request
  }

  func signal(mediaV2: Bool = false) throws -> URLRequest {
    guard var parts = URLComponents(string: binding.origin) else { throw CallError.invalidSession }
    parts.scheme = "wss"
    parts.path = "/v1/calls/signal"
    if mediaV2 { parts.queryItems = [URLQueryItem(name: "media", value: "2")] }
    guard let url = parts.url else { throw CallError.invalidSession }
    var request = URLRequest(url: url, timeoutInterval: 15)
    request.setValue("ios", forHTTPHeaderField: "X-SimpleChat-Client")
    return request
  }
}
