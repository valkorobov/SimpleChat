import ActivityKit
import SwiftUI
import WidgetKit

@main
struct CallWidgets: WidgetBundle {
  var body: some Widget {
    ActiveCall()
    Admission()
  }
}

private struct ActiveCall: Widget {
  var body: some WidgetConfiguration {
    ActivityConfiguration(for: CallActivityAttributes.self) { context in
      Panel(context).lockScreen
    } dynamicIsland: { context in
      Panel(context).island
    }
  }
}

private struct Admission: Widget {
  var body: some WidgetConfiguration {
    ActivityConfiguration(for: AdmissionActivityAttributes.self) { context in
      Panel(context).lockScreen
    } dynamicIsland: { context in
      Panel(context).island
    }
  }
}

// Derive all presentations from one snapshot. A stale snapshot still links
// back to the app, but doesn't claim a microphone state or allow a command.
private struct Panel {
  private let id: String
  private let route: String
  private var symbol = "phone.fill"
  private var title = "Откройте SimpleChat для проверки"
  private var detail: String?
  private var time: Date?
  private var countdown = false
  private var waiting = 0
  private var leave = false
  private var control: (action: String, version: Int, symbol: String, label: String)?
  private var link: (action: String, label: String)?
  private static let blue = Color(red: 0.38, green: 0.65, blue: 1)

  init(_ context: ActivityViewContext<CallActivityAttributes>) {
    let personal = context.attributes.kind == "personal"
    let state = context.state
    id = context.attributes.id
    route = personal ? "personal" : "open"
    guard !context.isStale else { return }
    if state.phase == "picking" {
      symbol = "rectangle.on.rectangle"
      title = "Выбор экрана"
      return
    }
    time = state.startedAt
    if state.phase == "reconnecting" {
      symbol = "wifi.exclamationmark"
      title = "Восстанавливаем соединение…"
      return
    }
    let paused = state.phase == "paused"
    guard state.phase == "connected" || paused else { return }
    let mic = state.mic ? "Микрофон включён" : "Микрофон выключен"
    if !personal {
      waiting = state.waiting
      leave = true
      detail = mic
    }
    if state.sharing {
      symbol = paused ? "pause.fill" : "rectangle.on.rectangle"
      title = paused ? "Показ приостановлен" : "Вы показываете экран"
      control = ("stopScreen", state.version, "stop.fill", "Остановить показ")
    } else if !personal {
      symbol = state.mic ? "mic.fill" : "mic.slash.fill"
      title = "Групповой звонок"
      let count = state.participants
      let noun = count == 1 ? "участник" : count < 5 ? "участника" : "участников"
      detail = "\(count) \(noun)\n\(mic)"
      if state.micAvailable {
        control = state.mic
          ? ("micOff", state.version, "mic.slash.fill", "Выключить микрофон")
          : ("micOn", state.version, "mic.fill", "Включить микрофон")
      }
    }
  }

  init(_ context: ActivityViewContext<AdmissionActivityAttributes>) {
    id = context.attributes.id
    route = "admission"
    let expiry = Date(timeIntervalSince1970: TimeInterval(context.state.expiresAt))
    guard !context.isStale, expiry > Date() else { return }
    switch context.state.status {
    case "approved":
      title = "Вход разрешён"
      symbol = "checkmark.circle.fill"
      link = ("admission", "Присоединиться")
    case "waiting":
      title = "Ждём решения ведущего"
      symbol = "hourglass"
      link = ("withdraw", "Отозвать запрос")
    default: return
    }
    time = expiry
    countdown = true
  }

  private func url(_ action: String) -> URL {
    URL(string: "simplechat://call-activity")!.appendingPathComponent(id).appendingPathComponent(action)
  }

  private var icon: some View {
    Image(systemName: symbol)
      .accessibilityLabel(detail ?? title)
  }

  @ViewBuilder private var timer: some View {
    if let time {
      Group {
        if countdown {
          Text(timerInterval: .distantPast...time, countsDown: true, showsHours: false)
        } else {
          Text(time, style: .timer)
        }
      }
      .font(.subheadline.monospacedDigit().weight(.medium))
      .multilineTextAlignment(.trailing)
      .lineLimit(1).minimumScaleFactor(0.7)
      .frame(width: countdown ? 44 : 62, alignment: .trailing)
    }
  }

  @ViewBuilder private var actions: some View {
    if let control {
      if #available(iOS 17, *) {
        Button(intent: CallControlIntent(id: id, version: control.version, action: control.action)) {
          if detail == nil {
            Label(control.label, systemImage: control.symbol)
              .font(.subheadline.weight(.semibold))
              .frame(maxWidth: .infinity, minHeight: 44)
              .background(.primary.opacity(0.14), in: Capsule())
          } else {
            Image(systemName: control.symbol).frame(width: 44, height: 44)
              .background(.primary.opacity(0.14), in: Circle())
          }
        }
        .buttonStyle(.plain)
        .accessibilityLabel(control.label)
      }
    }
    if leave {
      Link(destination: url("leave")) {
        Image(systemName: "phone.down.fill").foregroundStyle(.white).frame(width: 44, height: 44)
          .background(Color.red, in: Circle())
      }
      .accessibilityLabel("Выйти из звонка")
    }
  }

  @ViewBuilder private var queue: some View {
    if waiting > 0 {
      Link(destination: url("people")) {
        HStack(spacing: 6) {
          Image(systemName: "person.badge.clock").accessibilityHidden(true)
          Text("Ждут входа · \(waiting)")
          Image(systemName: "chevron.right").font(.caption2).accessibilityHidden(true)
        }
        .font(.subheadline.weight(.medium))
        .padding(.vertical, 6)
      }
    }
  }

  @ViewBuilder private var controls: some View {
    if let link {
      Link(destination: url(link.action)) {
        Text(link.label)
          .font(.subheadline.weight(.semibold))
          .frame(maxWidth: .infinity, minHeight: 44)
          .background(.primary.opacity(0.14), in: Capsule())
      }
    } else if control != nil || detail != nil {
      HStack(spacing: 10) {
        if let detail {
          VStack(alignment: .leading, spacing: 2) {
            Text(detail).font(.subheadline).foregroundStyle(.secondary)
            queue
          }
          Spacer(minLength: 0)
        }
        actions
      }
    }
  }

  var lockScreen: some View {
    VStack(alignment: .leading, spacing: 6) {
      HStack(spacing: 8) {
        icon.foregroundStyle(.tint).accessibilityHidden(true)
        Text(title).font(.headline)
        Spacer(minLength: 0)
        timer
      }
      controls
    }
    .lineLimit(2).minimumScaleFactor(0.83)
    .padding(.horizontal, 16).padding(.vertical, 12)
    .widgetURL(url(route))
  }

  var island: DynamicIsland {
    DynamicIsland {
      DynamicIslandExpandedRegion(.leading) {
        icon.foregroundStyle(Self.blue).padding(.leading, 5).accessibilityHidden(true)
      }
      DynamicIslandExpandedRegion(.center) {
        Text(title).font(.headline).lineLimit(2).minimumScaleFactor(0.8)
      }
      DynamicIslandExpandedRegion(.trailing) { timer.padding(.trailing, 5) }
      DynamicIslandExpandedRegion(.bottom) {
        controls.lineLimit(2).minimumScaleFactor(0.8)
      }
    } compactLeading: {
      icon.foregroundStyle(Self.blue)
    } compactTrailing: {
      ViewThatFits(in: .horizontal) {
        if time != nil { timer }
        Image(systemName: "ellipsis").accessibilityHidden(true)
      }
    } minimal: {
      icon.foregroundStyle(Self.blue)
    }
    .keylineTint(Self.blue)
    .widgetURL(url(route))
  }
}
