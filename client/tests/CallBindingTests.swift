// From client/ on macOS: swiftc modules/simplechat-calls/ios/CallBinding.swift tests/CallBindingTests.swift -o /tmp/check-call-binding && /tmp/check-call-binding
// No real Keychain access, microphone permission, APNs or network requests.
import Foundation

@main
struct CallBindingTests {
  static func main() throws {
    let now = try Date.ISO8601FormatStyle().parse("2026-12-27T09:00:10Z")
    precondition(CallInvitation.expired("2026-12-27T09:00:06Z", now: now))
    precondition(CallInvitation.expired("2026-12-27T09:00:06.824512+00:00", now: now))
    precondition(CallInvitation.expired("2026-12-27T12:00:05+03:00", now: now))
    precondition(!CallInvitation.expired("2026-12-27T09:00:07Z", now: now))
    precondition(!CallInvitation.expired("2026-12-27T09:00:15.001Z", now: now))
    precondition(!CallInvitation.expired(nil, now: now))
    precondition(!CallInvitation.expired("bad timestamp", now: now))

    let origin = "https://calls.test:8443"
    let session = UUID(), id = UUID()
    for bad in ["http://calls.test", "https://calls.test/path", "wss://calls.test",
      "https://user@calls.test", "https://calls.test?token=bad", "https://calls.test#secret"] {
      precondition(!CallBinding.valid(bad))
    }
    let item = try CallBinding.create(origin: origin, session: session)
    let other = try CallBinding.create(origin: origin, session: session)
    precondition(item.endpoint != other.endpoint && item.secret != other.secret)
    precondition(item.secret.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil)
    let restored = try JSONDecoder().decode(CallBinding.self, from: JSONEncoder().encode(item))
    precondition(item == restored)

    let requests = CallRequests(binding: restored, id: id)
    let path = origin + "/v1/calls/" + id.wire
    let authorization = "Call " + session.wire + ":" + item.secret
    let poll = try requests.request()
    precondition(poll.url?.absoluteString == path && poll.httpMethod == "GET")
    precondition(poll.value(forHTTPHeaderField: "X-SimpleChat-Client") == "ios")
    precondition(poll.value(forHTTPHeaderField: "X-Call-Endpoint") == item.endpoint.wire)
    precondition(poll.value(forHTTPHeaderField: "Authorization") == authorization)
    for action: CallRequests.Action in [.accept, .decline, .end, .ticket] {
      let requestID = UUID()
      let command = try requests.request(action, requestID: requestID)
      precondition(command.url?.absoluteString == path + "/" + action.rawValue)
      precondition(command.value(forHTTPHeaderField: "Authorization") == authorization)
      precondition(command.httpMethod == "POST")
      precondition(command.value(forHTTPHeaderField: "X-Call-Video") == (action == .accept ? "1" : nil))
      precondition(command.value(forHTTPHeaderField: "X-Call-Answer") == nil)
      let explicit = try requests.request(action, answerVideo: true)
      precondition(explicit.value(forHTTPHeaderField: "X-Call-Answer") == (action == .accept ? "video" : nil))
      let body = try JSONDecoder().decode([String: String].self, from: command.httpBody!)
      var expected = ["endpoint_id": item.endpoint.wire]
      if action != .ticket { expected["request_id"] = requestID.wire }
      precondition(body == expected)
    }
    let socket = try requests.signal()
    let upgraded = try requests.signal(mediaV2: true)
    precondition(upgraded.url?.absoluteString == "wss://calls.test:8443/v1/calls/signal?media=2")
    precondition(upgraded.value(forHTTPHeaderField: "Authorization") == nil)
    precondition(socket.url?.absoluteString == "wss://calls.test:8443/v1/calls/signal")
    precondition(socket.value(forHTTPHeaderField: "Authorization") == nil)
    precondition(socket.value(forHTTPHeaderField: "X-SimpleChat-Client") == "ios")
    print("Native call credentials and request boundaries verified")
  }
}
