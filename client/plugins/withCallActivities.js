const { withInfoPlist } = require('expo/config-plugins')
const withAppExtension = require('./withAppExtension')

module.exports = function withCallActivities(config) {
  config = withInfoPlist(config, mod => {
    mod.modResults.NSSupportsLiveActivities = true
    return mod
  })
  return withAppExtension(config, {
    targetName: 'SimpleChatCallWidgets',
    bundleIdentifier: config.ios.bundleIdentifier + '.call-activities',
    sources: ['call-activities/extension/CallWidgets.swift', 'call-activities/ios/CallActivityAttributes.swift'],
    sharedSources: ['call-activities/shared/CallActivityIntents.swift'],
    buildSettings: { SWIFT_ACTIVE_COMPILATION_CONDITIONS: '"$(inherited) CALL_ACTIVITY_WIDGET"' },
    infoPlist: { NSExtension: { NSExtensionPointIdentifier: 'com.apple.widgetkit-extension' } },
  })
}
