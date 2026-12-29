import AppIntents
import Foundation
#if !CALL_ACTIVITY_WIDGET
internal import SimpleChatCallActivities
#endif

// Both targets need the intent type. LiveActivityIntent executes in the app
// process, where the media session can verify the exact action and version.
@available(iOS 17, *)
struct CallControlIntent: LiveActivityIntent {
  static var title: LocalizedStringResource = "Управление звонком"
  static var isDiscoverable: Bool { false }
  static var authenticationPolicy: IntentAuthenticationPolicy { .requiresAuthentication }

  @Parameter(title: "Карточка") var activityID: String
  @Parameter(title: "Версия") var version: Int
  @Parameter(title: "Действие") var action: String

  init() {}

  init(id: String, version: Int, action: String) {
    self.activityID = id
    self.version = version
    self.action = action
  }

  func perform() async throws -> some IntentResult {
    #if !CALL_ACTIVITY_WIDGET
    await CallActivityActions.perform(id: activityID, version: version, action: action)
    #endif
    return .result()
  }
}
