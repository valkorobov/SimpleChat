import ExpoModulesCore
import UIKit

public final class TinyASRModule: Module {
  #if SIMPLECHAT_LOCAL_ASR
  private let recognizer = LocalSpeech()
  #endif

  public func definition() -> ModuleDefinition {
    Name("SimpleChatTinyASR")
    #if SIMPLECHAT_LOCAL_ASR
    Function("supports") { (duration: Double) in LocalSpeech.supports(duration) }
    // Register the job and cancellation on the same queue, in JS call order.
    AsyncFunction("recognize") { (id: Int, data: Data, duration: Double, promise: Promise) in
      guard UIApplication.shared.applicationState == .active else {
        return promise.reject("ERR_ASR_INACTIVE", "App is inactive")
      }
      self.recognizer.start(id: id, data: data, duration: duration) { text in
        if let text { promise.resolve(text) }
        else { promise.reject("ERR_ASR", "Local recognition unavailable") }
      }
    }.runOnQueue(.main)
    AsyncFunction("cancel") { (id: Int) in self.recognizer.cancel(id) }.runOnQueue(.main)
    OnAppEntersBackground { self.recognizer.cancel() }
    OnDestroy { self.recognizer.cancel() }
    #else
    Function("supports") { (_: Double) in false }
    #endif
  }
}
