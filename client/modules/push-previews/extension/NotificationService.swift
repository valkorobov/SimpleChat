import Foundation
import UserNotifications

final class NotificationService: UNNotificationServiceExtension {
  private let lock = NSLock()
  private var pending: ((UNNotificationContent?) -> Void)?

  override func didReceive(_ request: UNNotificationRequest,
    withContentHandler contentHandler: @escaping (UNNotificationContent) -> Void) {
    lock.withLock {
      pending = { result in contentHandler(result ?? request.content) }
    }
    guard let fields = PreviewText.open(request.content.userInfo),
      let content = request.content.mutableCopy() as? UNMutableNotificationContent else {
      finish(nil)
      return
    }
    content.title = fields.title
    content.body = fields.body
    finish(content)
  }

  override func serviceExtensionTimeWillExpire() {
    finish(nil)
  }

  private func finish(_ content: UNNotificationContent?) {
    let handler = lock.withLock {
      defer { pending = nil }
      return pending
    }
    handler?(content)
  }
}
