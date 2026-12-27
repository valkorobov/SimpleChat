import ExpoModulesCore
import UIKit

// The app switcher can snapshot a scene before React has processed AppState.
// Cover the whole scene, including presented sheets, without taking key status
// or moving the first responder out of a password field.
public final class ChatPrivacySubscriber: ExpoAppDelegateSubscriber {
  static weak var current: ChatPrivacySubscriber?
  static let check = Notification.Name("SimpleChatCheckPrivacy")
  private(set) var generation = 0
  private var covers: [ObjectIdentifier: UIWindow] = [:]

  public func subscriberDidRegister() {
    Self.current = self
    let center = NotificationCenter.default
    for event in [UIScene.willDeactivateNotification, UIScene.didEnterBackgroundNotification] {
      center.addObserver(self, selector: #selector(cover(_:)), name: event, object: nil)
    }
    center.addObserver(self, selector: #selector(checkAccess), name: UIScene.didActivateNotification, object: nil)
    center.addObserver(self, selector: #selector(timeChanged), name: UIApplication.significantTimeChangeNotification, object: nil)
    center.addObserver(self, selector: #selector(disconnect(_:)), name: UIScene.didDisconnectNotification, object: nil)
  }

  @objc private func cover(_ notification: Notification) {
    guard let scene = notification.object as? UIWindowScene else { return }
    protect(scene)
  }

  private func protect(_ scene: UIWindowScene) {
    generation += 1
    let key = ObjectIdentifier(scene)
    guard covers[key] == nil else { return }
    let window = UIWindow(windowScene: scene)
    let root = UIViewController()
    root.view.backgroundColor = .systemBackground
    root.view.accessibilityViewIsModal = true
    let icon = UIImageView(image: UIImage(systemName: "lock.fill"))
    icon.tintColor = .secondaryLabel
    icon.preferredSymbolConfiguration = UIImage.SymbolConfiguration(textStyle: .largeTitle)
    icon.translatesAutoresizingMaskIntoConstraints = false
    root.view.addSubview(icon)
    NSLayoutConstraint.activate([
      icon.centerXAnchor.constraint(equalTo: root.view.centerXAnchor),
      icon.centerYAnchor.constraint(equalTo: root.view.centerYAnchor)
    ])
    window.rootViewController = root
    window.windowLevel = .alert
    window.isUserInteractionEnabled = false
    covers[key] = window
    window.isHidden = false
    window.layoutIfNeeded()
  }

  @objc private func timeChanged() {
    for case let scene as UIWindowScene in UIApplication.shared.connectedScenes where scene.activationState == .foregroundActive {
      protect(scene)
    }
    checkAccess()
  }

  @objc private func checkAccess() {
    generation += 1
    NotificationCenter.default.post(name: Self.check, object: self)
  }

  // JS acknowledges the current activation only after rendering a safe screen.
  func reveal(_ ticket: Int) {
    guard ticket == generation else { return }
    for (id, cover) in covers where cover.windowScene?.activationState == .foregroundActive {
      covers.removeValue(forKey: id)?.isHidden = true
    }
  }

  @objc private func disconnect(_ notification: Notification) {
    guard let scene = notification.object as? UIWindowScene else { return }
    covers.removeValue(forKey: ObjectIdentifier(scene))?.isHidden = true
  }
}
