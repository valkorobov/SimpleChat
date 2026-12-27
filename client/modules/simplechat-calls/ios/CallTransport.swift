import Foundation
import WebRTC

struct CallTicket: Decodable {
  struct Server: Decodable {
    let urls: [String]
    let username: String?
    let credential: String?
  }
  let ticket: String
  let ice_servers: [Server]
  let relay_only: Bool
  let video_enabled: Bool?

  func refreshICE(after age: Duration) -> Bool {
    // A signaling socket may survive well beyond the one-hour TURN credentials.
    age >= .seconds(50 * 60) && ice_servers.contains { server in
      server.urls.contains { $0.hasPrefix("turn:") || $0.hasPrefix("turns:") }
    }
  }
}

private struct Snapshot: Decodable {
  struct Call: Decodable {
    let call_id: UUID
    let chat_id: UUID
    let direction: String
    let state: String
    let selected: Bool
    let peer_name: String
    let requested_media: String?
    let answered_media: String?
  }
  let call: Call?
}

private final class NoRedirect: NSObject, URLSessionTaskDelegate {
  func urlSession(_ session: URLSession, task: URLSessionTask,
    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
    completionHandler: @escaping (URLRequest?) -> Void) {
    completionHandler(nil)
  }
}

final class CallTransport {
  private static let session: URLSession = {
    let configuration = URLSessionConfiguration.ephemeral
    configuration.httpCookieStorage = nil
    configuration.urlCache = nil
    configuration.urlCredentialStorage = nil
    configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
    return URLSession(configuration: configuration, delegate: NoRedirect(), delegateQueue: nil)
  }()

  enum Event {
    case details(chat: UUID, video: Bool)
    case selected(video: Bool)
    case connected
    case recovering
    case ended, answeredElsewhere, failed
  }

  private let requests: CallRequests
  private let caller: Bool
  private let video: CallVideo
  private let emit: (Event) -> Void
  private var peer: CallPeer?
  private var control: Task<Void, Never>?
  private var timer: Timer?
  private var socket: URLSessionWebSocketTask?
  private var generation: Int?
  private var muted = false
  private var closed = false
  private var selected = false
  private var accepting = false
  private var requestedRestart = false
  private var lastFrame = ContinuousClock.now
  private var disconnected: ContinuousClock.Instant?
  private var offline: ContinuousClock.Instant?

  init(binding: CallBinding, id: UUID, caller: Bool, video: CallVideo, emit: @escaping (Event) -> Void) {
    requests = CallRequests(binding: binding, id: id)
    self.caller = caller
    self.video = video
    self.emit = emit
  }

  private static func fetch<T: Decodable>(_ request: URLRequest) async throws -> T {
    let (data, response) = try await Self.session.data(for: request)
    guard let status = (response as? HTTPURLResponse)?.statusCode else { throw CallError.invalidResponse }
    if [401, 403, 404, 409, 410].contains(status) { throw CallError.expired }
    guard status == 200 else { throw CallError.disconnected }
    return try JSONDecoder().decode(T.self, from: data)
  }

  func ring() {
    guard !selected, !accepting, !closed, control == nil else { return }
    control = Task { @MainActor in
      let start = ContinuousClock.now
      var lastSuccess = start
      while !Task.isCancelled, !closed {
        guard start.duration(to: .now) < .seconds(32), lastSuccess.duration(to: .now) < .seconds(10) else {
          return emit(.ended)
        }
        do {
          let snapshot: Snapshot = try await Self.fetch(requests.request())
          guard !Task.isCancelled, !closed else { return }
          guard let call = snapshot.call, call.call_id == requests.id,
            call.direction == (caller ? "outgoing" : "incoming") else { return emit(.ended) }
          lastSuccess = .now
          emit(.details(chat: call.chat_id, video: call.requested_media == "video"))
          if call.state == "accepted" {
            if caller && call.selected { beginMedia(answeredVideo: call.answered_media == "video") }
            else { emit(.answeredElsewhere) }
            return
          }
          if caller && !call.selected { return emit(.ended) }
        } catch CallError.expired {
          if !Task.isCancelled { emit(.ended) }
          return
        } catch {}
        try? await Task.sleep(for: .seconds(1))
      }
    }
  }

  func answer(video: Bool) {
    guard !closed, !caller, !accepting, !selected else { return }
    accepting = true
    control?.cancel()
    control = Task { @MainActor in
      let requestID = UUID()
      for attempt in 0...1 {
        do {
          let snapshot: Snapshot = try await Self.fetch(requests.request(.accept, requestID: requestID,
            answerVideo: video))
          guard !closed, !Task.isCancelled else { return }
          guard let call = snapshot.call, call.call_id == requests.id, call.state == "accepted",
            call.selected, call.direction == "incoming" else { return emit(.answeredElsewhere) }
          emit(.details(chat: call.chat_id, video: call.requested_media == "video"))
          beginMedia(answeredVideo: video && call.answered_media == "video")
          return
        } catch CallError.expired {
          if !closed { emit(.answeredElsewhere) }
          return
        } catch {
          if closed || Task.isCancelled { return }
          if attempt == 1 { emit(.failed) }
        }
      }
    }
  }

  func close(notify: Bool) {
    guard !closed else { return }
    closed = true
    timer?.invalidate()
    control?.cancel()
    socket?.cancel(with: .normalClosure, reason: nil)
    if let peer { peer.close() }
    else { video.close() }
    peer = nil
    guard notify else { return }
    let actions: [CallRequests.Action] = selected || caller ? [.end] : (accepting ? [.decline, .end] : [.decline])
    Task { [requests] in
      for action in actions {
        guard let request = try? requests.request(action) else { return }
        if let _: Snapshot = try? await Self.fetch(request) { break }
      }
    }
  }

  func mute(_ muted: Bool) {
    self.muted = muted
    peer?.mute(muted)
  }

  private func beginMedia(answeredVideo: Bool) {
    guard !closed, !selected else { return }
    selected = true
    video.selected(video: answeredVideo)
    emit(.selected(video: answeredVideo))
    guard !closed else { return }
    peer = CallPeer(caller: caller, video: video, output: { [weak self] in self?.send($0) },
      state: { [weak self] in self?.connection($0) })
    peer?.mute(muted)
    disconnected = .now
    timer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in self?.check() }
    control = Task { @MainActor in
      var legacy = false
      while !closed && !Task.isCancelled {
        var negotiating = false
        do {
          var ticket: CallTicket = try await Self.fetch(requests.request(.ticket))
          var issued = ContinuousClock.now
          guard !closed, !Task.isCancelled else { return }
          negotiating = ticket.video_enabled == true && !legacy
          let stream = Self.session.webSocketTask(with: try requests.signal(mediaV2: negotiating))
          stream.maximumMessageSize = 128 * 1024
          socket = stream
          lastFrame = .now
          generation = nil
          stream.resume()
          send(["ticket": ticket.ticket])
          while !closed {
            let frame = try await stream.receive()
            guard !closed else { return }
            guard case .string(let value) = frame,
              let data = try JSONSerialization.jsonObject(with: Data(value.utf8)) as? [String: Any],
              let type = data["type"] as? String else { throw CallError.invalidResponse }
            lastFrame = .now
            switch type {
            case "ping": send(["type": "pong"])
            case "ended": return emit(.ended)
            case "ready": negotiating = false
            default:
              if type == "start" {
                if ticket.refreshICE(after: issued.duration(to: .now)) {
                  video.suspend()
                  ticket = try await Self.fetch(requests.request(.ticket))
                  guard !closed, !Task.isCancelled else { return }
                  issued = .now
                }
                generation = data["generation"] as? Int
                offline = nil
                requestedRestart = false
              }
              try await peer?.receive(data, ticket: ticket, extensions: !legacy)
            }
          }
        } catch CallError.expired {
          if !closed { emit(.ended) }
          return
        } catch {
          guard !closed else { return }
          video.suspend()
          socket?.cancel(with: .goingAway, reason: nil)
          socket = nil
          if offline == nil { offline = .now }
          // A legacy gateway can reject a versioned URL before ready. Never
          // replay the first one-use ticket on the unversioned connection.
          if negotiating { legacy = true; continue }
          try? await Task.sleep(for: .seconds(1))
        }
      }
    }
  }

  private func send(_ frame: [String: Any]) {
    guard !closed, let socket, let data = try? JSONSerialization.data(withJSONObject: frame) else { return }
    socket.send(.string(String(decoding: data, as: UTF8.self))) { [weak socket] error in
      if error != nil { socket?.cancel(with: .goingAway, reason: nil) }
    }
  }

  private func connection(_ state: RTCPeerConnectionState) {
    guard !closed else { return }
    switch state {
    case .connected:
      disconnected = nil
      requestedRestart = false
      emit(.connected)
    case .failed, .disconnected:
      if disconnected == nil { disconnected = .now }
      emit(.recovering)
    default: break
    }
  }

  private func check() {
    guard !closed else { return }
    peer?.tick()
    if let offline, offline.duration(to: .now) >= .seconds(12) { return emit(.failed) }
    if socket != nil && lastFrame.duration(to: .now) > .seconds(13) {
      socket?.cancel(with: .goingAway, reason: nil)
    }
    guard let disconnected else { return }
    let elapsed = disconnected.duration(to: .now)
    if elapsed >= .seconds(20) { return emit(.failed) }
    if elapsed >= .seconds(5), let generation, !requestedRestart, socket != nil {
      requestedRestart = true
      send(["type": "restart", "generation": generation])
    }
  }
}
