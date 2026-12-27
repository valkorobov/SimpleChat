import ExpoModulesCore
import UIKit
import AVFoundation

public final class ChatInteractionsModule: Module {
  private let voice = VoiceAudio()
  private let start = ContinuousClock.now
  private var privacyObserver: NSObjectProtocol?

  public func definition() -> ModuleDefinition {
    Name("ChatInteractions")
    AsyncFunction("voicePermission") { (promise: Promise) in
      AVAudioSession.sharedInstance().requestRecordPermission { allowed in promise.resolve(allowed) }
    }.runOnQueue(.main)
    AsyncFunction("voiceStart") { (id: String, source: String?) in
      try self.voice.begin(id, source: source)
    }.runOnQueue(.main)
    AsyncFunction("voicePath") { try self.voice.path().absoluteString }.runOnQueue(.main)
    AsyncFunction("voiceStatus") { (id: String) in self.voice.status(id) }.runOnQueue(.main)
    AsyncFunction("voiceFinish") { (id: String) in try self.voice.finish(id) }.runOnQueue(.main)
    AsyncFunction("voiceClear") { (id: String) in self.voice.clear(id) }.runOnQueue(.main)
    AsyncFunction("voiceControl") { (id: String, play: Bool, time: Double) in
      try self.voice.control(id, play: play, position: time)
    }.runOnQueue(.main)
    AsyncFunction("voiceFeedback") {
      UIImpactFeedbackGenerator(style: .light).impactOccurred()
    }.runOnQueue(.main)
    Constant("tabletLayout") { true }

    AsyncFunction("cacheDirectory") { () throws -> String in
      let files = FileManager.default
      var url = try files.url(for: .applicationSupportDirectory, in: .userDomainMask,
        appropriateFor: nil, create: true).appendingPathComponent("SimpleChat", isDirectory: true)
      try files.createDirectory(at: url, withIntermediateDirectories: true)
      var attributes = URLResourceValues()
      attributes.isExcludedFromBackup = true
      try url.setResourceValues(attributes)
      return url.path
    }

    Function("elapsedMilliseconds") { () -> Double in
      let elapsed = self.start.duration(to: .now).components
      return Double(elapsed.seconds) * 1000 + Double(elapsed.attoseconds) / 1e15
    }

    Events("onPrivacyCheck")
    OnStartObserving {
      self.privacyObserver = NotificationCenter.default.addObserver(
        forName: ChatPrivacySubscriber.check, object: nil, queue: .main
      ) { [weak self] _ in
        self?.sendEvent("onPrivacyCheck", [:])
      }
    }
    OnStopObserving {
      if let observer = self.privacyObserver { NotificationCenter.default.removeObserver(observer) }
      self.privacyObserver = nil
    }
    AsyncFunction("privacyTicket") { ChatPrivacySubscriber.current?.generation ?? 0 }.runOnQueue(.main)
    AsyncFunction("reveal") { (ticket: Int) in
      ChatPrivacySubscriber.current?.reveal(ticket)
    }.runOnQueue(.main)

    View(TabletWindowView.self) {
      Events("onGeometry")
    }

    View(TabletComposerView.self) {
      Events("onSend")
      Prop("sendTitle") { (view, title: String?) in
        view.sendTitle = title
      }
    }

    View(ContextActionsView.self) {
      Events("onMenuVisibility", "onMenuChoice")
      Prop("items") { (view, items: [MenuItem]) in
        view.items = items
      }
    }

    AsyncFunction("copyText") { (text: String) in
      UIPasteboard.general.string = text
    }.runOnQueue(.main)
  }
}

struct MenuItem: Record {
  @Field var id: String = ""
  @Field var title: String = ""
  @Field var symbol: String?
  @Field var reaction: String?
  @Field var selected: Bool = false
  @Field var destructive: Bool = false
}

// Attach to the actual bubble or member row. A separate hit target would intercept
// taps on files and interfere with scrolling. The anchor itself has no layout.
final class ContextActionsView: ExpoView, UIContextMenuInteractionDelegate {
  let onMenuVisibility = EventDispatcher()
  let onMenuChoice = EventDispatcher()
  private lazy var interaction = UIContextMenuInteraction(delegate: self)
  private var showing = false
  var items: [MenuItem] = [] {
    didSet {
      // UIKit snapshots actions when it opens. A role or a reaction can change
      // on another device while that snapshot is on the screen.
      if showing && oldValue.map(\.id) != items.map(\.id) { dismiss() }
    }
  }

  override func didMoveToSuperview() {
    super.didMoveToSuperview()
    if let previous = interaction.view { previous.removeInteraction(interaction) }
    superview?.addInteraction(interaction)
  }

  override func didMoveToWindow() {
    super.didMoveToWindow()
    if window == nil { dismiss() }
  }

  @objc private func dismiss() {
    if showing { interaction.dismissMenu() }
  }

  // UIKit's default lift inserts a temporary sibling next to the source view.
  // Fabric owns that array and may remove/reorder rows while the menu is open
  // (role change, message deletion, membership loss). Lift a detached copy.
  private func preview() -> UITargetedPreview? {
    guard let source = interaction.view, let window = source.window,
      let copy = source.snapshotView(afterScreenUpdates: false) else { return nil }
    let bounds = source.bounds
    let center = source.convert(CGPoint(x: bounds.midX, y: bounds.midY), to: window)
    let parameters = UIPreviewParameters()
    parameters.backgroundColor = .clear
    parameters.visiblePath = UIBezierPath(roundedRect: bounds, cornerRadius: source.layer.cornerRadius)
    return UITargetedPreview(view: copy, parameters: parameters,
      target: UIPreviewTarget(container: window, center: center))
  }

  func contextMenuInteraction(_ interaction: UIContextMenuInteraction, configuration: UIContextMenuConfiguration,
    highlightPreviewForItemWithIdentifier identifier: NSCopying) -> UITargetedPreview? {
    preview()
  }

  func contextMenuInteraction(_ interaction: UIContextMenuInteraction, configuration: UIContextMenuConfiguration,
    dismissalPreviewForItemWithIdentifier identifier: NSCopying) -> UITargetedPreview? {
    preview()
  }

  func contextMenuInteraction(_ interaction: UIContextMenuInteraction,
    configurationForMenuAtLocation location: CGPoint) -> UIContextMenuConfiguration? {
    guard !items.isEmpty else { return nil }
    return UIContextMenuConfiguration(identifier: nil, previewProvider: nil) { [weak self] _ in
      guard let self else { return nil }
      var children: [UIMenuElement] = []
      let reactions = self.items.filter { $0.reaction != nil }
      for start in stride(from: 0, to: reactions.count, by: 4) {
        let row = reactions.dropFirst(start).prefix(4).map(self.action)
        let group = UIMenu(options: .displayInline, children: row)
        group.preferredElementSize = .small
        children.append(group)
      }
      children.append(contentsOf: self.items.filter { $0.reaction == nil }.map(self.action))
      return UIMenu(children: children)
    }
  }

  // Small menu actions use icons. Render the same system emoji as the bubble,
  // keeping the full spoken command for VoiceOver and the selected state for UIKit.
  private func reactionIcon(_ text: String) -> UIImage {
    let style: [NSAttributedString.Key: Any] = [.font: UIFont.systemFont(ofSize: 23)]
    let glyph = text as NSString
    let size = glyph.size(withAttributes: style)
    return UIGraphicsImageRenderer(size: size).image { _ in
      glyph.draw(at: .zero, withAttributes: style)
    }.withRenderingMode(.alwaysOriginal)
  }

  private func action(_ item: MenuItem) -> UIAction {
    let image = item.reaction.map(reactionIcon) ?? item.symbol.flatMap { UIImage(systemName: $0) }
    let action = UIAction(title: item.title, image: image,
      attributes: item.destructive ? .destructive : [], state: item.selected ? .on : .off) { [weak self] _ in
        guard let self, self.window != nil, self.items.contains(where: { $0.id == item.id }) else { return }
        self.onMenuChoice(["id": item.id])
      }
    action.accessibilityLabel = item.title
    return action
  }

  func contextMenuInteraction(_ interaction: UIContextMenuInteraction,
    willDisplayMenuFor configuration: UIContextMenuConfiguration, animator: UIContextMenuInteractionAnimating?) {
    showing = true
    NotificationCenter.default.addObserver(self, selector: #selector(dismiss),
      name: UIApplication.willResignActiveNotification, object: nil)
    onMenuVisibility(["visible": true])
  }

  func contextMenuInteraction(_ interaction: UIContextMenuInteraction,
    willEndFor configuration: UIContextMenuConfiguration, animator: UIContextMenuInteractionAnimating?) {
    NotificationCenter.default.removeObserver(self, name: UIApplication.willResignActiveNotification, object: nil)
    showing = false
    let finish = { [weak self] in
      guard let self, !self.showing else { return }
      self.onMenuVisibility(["visible": false])
    }
    if let animator { animator.addCompletion(finish) } else { finish() }
  }
}
