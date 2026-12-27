import ExpoModulesCore

public final class SimpleChatPushPreviewsModule: Module {
  public func definition() -> ModuleDefinition {
    Name("SimpleChatPushPreviews")

    Function("activate") { (accountId: String, sessionId: String, server: String) throws -> [String: Any] in
      guard #available(iOS 17, *) else { return ["supported": false, "enabled": false] }
      return try PreviewStore.update { state in
        try state.activate(accountId: accountId, sessionId: sessionId, server: server)
      }
    }

    Function("setEnabled") { (sessionId: String, enabled: Bool) throws -> [String: Any] in
      guard #available(iOS 17, *) else { return ["supported": false, "enabled": false] }
      return try PreviewStore.update { state in
        try state.setEnabled(sessionId: sessionId, enabled: enabled)
      }
    }

    Function("clear") { (sessionId: String?) throws in
      try PreviewStore.update { state in state.clear(sessionId: sessionId) }
    }
  }
}
