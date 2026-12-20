import ExpoModulesCore
import UIKit

// The app switcher can snapshot a scene before React has processed AppState.
// Cover the whole scene, including presented sheets, without taking key status
// or moving the first responder out of a password field.
public final class ChatPrivacySubscriber: ExpoAppDelegateSubscriber {
  private var covers: [ObjectIdentifier: UIWindow] = [:]

  public func subscriberDidRegister() {
    let center = NotificationCenter.default
    for event in [UIScene.willDeactivateNotification, UIScene.didEnterBackgroundNotification] {
      center.addObserver(self, selector: #selector(cover(_:)), name: event, object: nil)
    }
    for event in [UIScene.didActivateNotification, UIScene.didDisconnectNotification] {
      center.addObserver(self, selector: #selector(uncover(_:)), name: event, object: nil)
    }
  }

  @objc private func cover(_ notification: Notification) {
    guard let scene = notification.object as? UIWindowScene else { return }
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

  @objc private func uncover(_ notification: Notification) {
    guard let scene = notification.object as? UIWindowScene else { return }
    covers.removeValue(forKey: ObjectIdentifier(scene))?.isHidden = true
  }
}
