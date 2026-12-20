import ExpoModulesCore
import UIKit

// An iPad scene can occupy only part of the display. Track its own docked
// keyboard (including the hardware keyboard's shortcut bar) in local points.
// The floating keyboard must not move the entire conversation above it.
final class TabletWindowView: ExpoView {
  let onGeometry = EventDispatcher()
  private var lastInset: CGFloat?
  private var lastTop: CGFloat?
  private var lastClass: UIUserInterfaceSizeClass?

  required init(appContext: AppContext? = nil) {
    super.init(appContext: appContext)
    isUserInteractionEnabled = false
    let guide = keyboardLayoutGuide
    guide.followsUndockedKeyboard = false
    let marker = UIView()
    marker.translatesAutoresizingMaskIntoConstraints = false
    addSubview(marker)
    NSLayoutConstraint.activate([
      marker.leadingAnchor.constraint(equalTo: leadingAnchor),
      marker.widthAnchor.constraint(equalToConstant: 0),
      marker.topAnchor.constraint(equalTo: guide.topAnchor),
      marker.bottomAnchor.constraint(equalTo: bottomAnchor)
    ])
    if #available(iOS 17.0, *) {
      registerForTraitChanges([UITraitHorizontalSizeClass.self]) { (view: TabletWindowView, _: UITraitCollection) in
        view.setNeedsLayout()
      }
    }
  }

  // After Zoom in Windowed Apps, UIKit can retain the floating window's
  // smaller safe area underneath the system status bar. Only move the stacks
  // if the bar actually overlaps this window and UIKit hasn't covered it.
  private func uncoveredBar(in window: UIWindow) -> CGFloat {
    guard #available(iOS 26.0, *), let scene = window.windowScene,
      let bar = scene.statusBarManager, !bar.isStatusBarHidden else { return 0 }
    let screen = scene.screen.coordinateSpace
    let frame = window.convert(window.bounds, to: screen)
    let overlap = max(0, bar.statusBarFrame.height - max(0, frame.minY - screen.bounds.minY))
    // Both navigation controllers still apply the window's own top inset.
    return max(0, overlap - window.safeAreaInsets.top)
  }

  override func safeAreaInsetsDidChange() {
    super.safeAreaInsetsDidChange()
    setNeedsLayout()
  }

  override func layoutSubviews() {
    super.layoutSubviews()
    guard let window, bounds.height > 0 else { return }
    let frame = keyboardLayoutGuide.layoutFrame
    let inset = frame.isEmpty ? 0 : bounds.intersection(frame).height
    let top = uncoveredBar(in: window)
    let sizeClass = traitCollection.horizontalSizeClass
    guard lastInset != inset || lastTop != top || lastClass != sizeClass else { return }
    lastInset = inset
    lastTop = top
    lastClass = sizeClass
    onGeometry(["compact": sizeClass == .compact, "bottom": inset, "top": top])
  }
}

// Only the composer has this view in its responder chain. Search, password
// fields and presented editors keep their own Return behaviour.
final class TabletComposerView: ExpoView {
  let onSend = EventDispatcher()
  var sendTitle: String?
  private var lastSize: CGSize = .zero

  // A rotation can shrink a six-line editor to one line. UIKit can leave
  // the caret offscreen until the next keystroke. Scroll the current range
  // without changing the selection, first responder or marked text.
  override func layoutSubviews() {
    super.layoutSubviews()
    let previous = lastSize
    lastSize = bounds.size
    guard bounds.width != previous.width || bounds.height < previous.height,
      let editor = focusedEditor(in: self), editor.markedTextRange == nil else { return }
    editor.scrollRangeToVisible(editor.selectedRange)
  }

  private func focusedEditor(in parent: UIView) -> UITextView? {
    for view in parent.subviews {
      if let editor = view as? UITextView, editor.isFirstResponder { return editor }
      if let editor = focusedEditor(in: view) { return editor }
    }
    return nil
  }

  override var keyCommands: [UIKeyCommand]? {
    guard let sendTitle else { return nil }
    let command = UIKeyCommand(input: "\r", modifierFlags: .command, action: #selector(sendMessage))
    command.discoverabilityTitle = sendTitle
    command.wantsPriorityOverSystemBehavior = true
    return [command]
  }

  @objc private func sendMessage() {
    guard window != nil, sendTitle != nil else { return }
    onSend()
  }
}
