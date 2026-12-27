// From client/ on macOS 14+: swiftc modules/push-previews/ios/PreviewStore.swift tests/PushPreviews.swift -o /tmp/check-previews && /tmp/check-previews
// All keys are disposable. The test never opens the system Keychain.
import CryptoKit
import Foundation

@main
struct PushPreviews {
  @available(macOS 14, *)
  static func main() throws {
    let account = UUID().uuidString.lowercased()
    let session = UUID().uuidString
    let server = "https://chat.test"
    var state = PreviewState()
    let settings = try state.activate(accountId: account, sessionId: session, server: server)
    let encoded = settings["publicKey"] as! String
    let key = try P256.KeyAgreement.PublicKey(x963Representation: Data(base64Encoded: encoded)!)
    state = try JSONDecoder().decode(PreviewState.self, from: JSONEncoder().encode(state))
    let restored = try state.activate(accountId: account, sessionId: session, server: server)
    precondition(restored["publicKey"] as? String == encoded)

    let chat = UUID().uuidString.lowercased(), member = UUID().uuidString.lowercased()
    let fields = Data(#"{"title":"Чат","body":"Анна · Фото — Встречаемся здесь"}"#.utf8)
    for kind in ["message", "membership", "security"] {
      let destination = kind == "security" ? "23" : "\(chat)|\(member)"
      let info = Data("simplechat.push.v1|\(account)|\(kind)|\(destination)".utf8)
      var sender = try HPKE.Sender(recipientKey: key, ciphersuite: .P256_SHA256_AES_GCM_256, info: info)
      let wire = try sender.encapsulatedKey + sender.seal(fields)
      var payload: [String: Any] = kind == "security" ? ["event_id": 23] : ["chat_id": chat, "membership_id": member]
      payload["kind"] = kind
      payload["preview"] = ["version": 1, "ciphertext": wire.base64EncodedString()]
      let content = PreviewText.open(payload) { state }
      precondition(content?.title == "Чат" && content?.body == "Анна · Фото — Встречаемся здесь")
      var hidden = state
      _ = try hidden.setEnabled(sessionId: session, enabled: false)
      precondition(PreviewText.open(payload, read: { hidden }) == nil)
      _ = try hidden.setEnabled(sessionId: session, enabled: true)
      precondition(PreviewText.open(payload, read: { hidden }) == nil)
      var reads = 0
      let afterLogout = PreviewText.open(payload) {
        reads += 1
        return reads == 1 ? state : PreviewState()
      }
      precondition(afterLogout == nil)
      var unknown = payload
      unknown["preview"] = ["version": 2, "ciphertext": wire.base64EncodedString()]
      precondition(PreviewText.open(unknown, read: { state }) == nil)
      payload[kind == "security" ? "event_id" : "chat_id"] = kind == "security" ? 24 : UUID().uuidString
      precondition(PreviewText.open(payload, read: { state }) == nil)
    }

    let hidden = try state.setEnabled(sessionId: session, enabled: false)
    precondition(hidden["enabled"] as? Bool == false && state.active?.key == nil)
    state.clear(sessionId: session)
    let next = UUID().uuidString
    let another = try state.activate(accountId: account, sessionId: next, server: "https://other.test")
    precondition(another["enabled"] as? Bool == true)
    let repeated = try state.activate(accountId: account, sessionId: next, server: server)
    precondition(repeated["publicKey"] == nil)
    let shown = try state.setEnabled(sessionId: next, enabled: true)
    precondition(shown["publicKey"] as? String != encoded)
    state.clear(sessionId: session)
    precondition(state.active?.session == UUID(uuidString: next))
    state.clear(sessionId: nil)
    precondition(state.active == nil)
    print("Push previews verified")
  }
}
