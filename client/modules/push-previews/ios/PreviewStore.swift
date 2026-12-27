import CryptoKit
import Foundation
import Security

private enum PreviewError: Error {
  case storage, invalidSession
}

// One atomic Keychain item. Only the current session can have a private key.
// The app keeps its authentication credentials in its own access group.
struct PreviewState: Codable, Equatable {
  struct Binding: Codable, Equatable {
    let account: UUID
    let session: UUID
    let profile: Data
    var key: Data?
  }

  private var disabled = Set<Data>()
  private(set) var active: Binding?

  mutating func activate(accountId: String, sessionId: String, server: String) throws -> [String: Any] {
    guard let account = UUID(uuidString: accountId), let session = UUID(uuidString: sessionId),
      !server.isEmpty else { throw PreviewError.invalidSession }
    // Keep only an opaque preference ID after sign-out, scoped to this server.
    let profile = Data(SHA256.hash(data: Data("\(server)|\(account.uuidString)".utf8)))
    if active?.session != session || active?.profile != profile {
      active = Binding(account: account, session: session, profile: profile, key: nil)
    }
    return try setEnabled(sessionId: sessionId, enabled: !disabled.contains(profile))
  }

  mutating func setEnabled(sessionId: String, enabled: Bool) throws -> [String: Any] {
    guard var binding = active, binding.session == UUID(uuidString: sessionId) else {
      throw PreviewError.invalidSession
    }
    if !enabled {
      disabled.insert(binding.profile)
      active?.key = nil
      return ["supported": true, "enabled": false]
    }
    let key = try binding.key.map { try P256.KeyAgreement.PrivateKey(rawRepresentation: $0) }
      ?? P256.KeyAgreement.PrivateKey()
    binding.key = key.rawRepresentation
    active = binding
    disabled.remove(binding.profile)
    return ["supported": true, "enabled": true, "publicKey": key.publicKey.x963Representation.base64EncodedString()]
  }

  mutating func clear(sessionId: String?) {
    if let sessionId, active?.session != UUID(uuidString: sessionId) { return }
    active = nil
  }
}

enum PreviewStore {
  private static let lock = NSLock()

  private static func query() throws -> [String: Any] {
    guard let group = Bundle.main.object(forInfoDictionaryKey: "SimpleChatPreviewAccessGroup") as? String,
      !group.isEmpty else { throw PreviewError.storage }
    return [
      kSecClass as String: kSecClassGenericPassword,
      kSecAttrAccessGroup as String: group,
      kSecAttrService as String: "SimpleChat.PushPreviews",
      kSecAttrAccount as String: "v1"
    ]
  }

  static func read() throws -> PreviewState {
    var match = try query()
    match[kSecReturnData as String] = true
    var value: CFTypeRef?
    let result = SecItemCopyMatching(match as CFDictionary, &value)
    if result == errSecItemNotFound { return PreviewState() }
    guard result == errSecSuccess, let data = value as? Data else { throw PreviewError.storage }
    return try JSONDecoder().decode(PreviewState.self, from: data)
  }

  static func update<T>(_ change: (inout PreviewState) throws -> T) throws -> T {
    try lock.withLock {
      let before = try read()
      var state = before
      let result = try change(&state)
      guard state != before else { return result }
      let match = try query()
      let data = try JSONEncoder().encode(state)
      let changes = [kSecValueData as String: data]
      var status = SecItemUpdate(match as CFDictionary, changes as CFDictionary)
      if status == errSecItemNotFound {
        var item = match
        item[kSecValueData as String] = data
        item[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        status = SecItemAdd(item as CFDictionary, nil)
      }
      guard status == errSecSuccess else { throw PreviewError.storage }
      return result
    }
  }
}

struct PreviewText: Decodable {
  let title: String
  let body: String

  private struct Payload: Decodable {
    struct Envelope: Decodable {
      let version: Int
      let ciphertext: Data
    }

    let kind: String
    let chat_id: UUID?
    let membership_id: UUID?
    let event_id: Int64?
    let preview: Envelope

    func context(account: UUID) -> Data? {
      let target: String
      switch kind {
      case "security":
        guard let event_id, event_id > 0 else { return nil }
        target = String(event_id)
      case "message", "membership":
        guard let chat_id, let membership_id else { return nil }
        target = "\(chat_id.uuidString)|\(membership_id.uuidString)"
      default:
        return nil
      }
      return Data("simplechat.push.v1|\(account.uuidString)|\(kind)|\(target)".lowercased().utf8)
    }
  }

  static func open(_ userInfo: [AnyHashable: Any], read: () throws -> PreviewState = PreviewStore.read) -> PreviewText? {
    guard #available(iOS 17, macOS 14, *),
      JSONSerialization.isValidJSONObject(userInfo),
      let data = try? JSONSerialization.data(withJSONObject: userInfo),
      let payload = try? JSONDecoder().decode(Payload.self, from: data),
      payload.preview.version == 1, payload.preview.ciphertext.count > 65 + 16,
      let binding = try? read().active, let raw = binding.key,
      let info = payload.context(account: binding.account) else { return nil }
    do {
      let encrypted = payload.preview.ciphertext
      let key = try P256.KeyAgreement.PrivateKey(rawRepresentation: raw)
      var recipient = try HPKE.Recipient(privateKey: key, ciphersuite: .P256_SHA256_AES_GCM_256,
        info: info, encapsulatedKey: encrypted.prefix(65))
      let clear = try recipient.open(encrypted.dropFirst(65))
      let fields = try JSONDecoder().decode(PreviewText.self, from: clear)
      // The app may have disabled previews or changed accounts during decryption.
      guard !fields.title.isEmpty, !fields.body.isEmpty, try read().active == binding else { return nil }
      return fields
    } catch {
      return nil
    }
  }
}
