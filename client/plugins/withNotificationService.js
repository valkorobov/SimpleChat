const { withEntitlementsPlist, withInfoPlist } = require('expo/config-plugins')
const withAppExtension = require('./withAppExtension')

const groupsKey = 'keychain-access-groups'
const prefix = '$(AppIdentifierPrefix)'

module.exports = function withNotificationService(config) {
  const appId = config.ios.bundleIdentifier
  const bundleIdentifier = appId + '.notification-service'
  const shared = prefix + appId + '.push-previews'

  config = withEntitlementsPlist(config, mod => {
    // Keep the private group first so existing SecureStore items stay private.
    const groups = mod.modResults[groupsKey] ?? []
    mod.modResults[groupsKey] = [...new Set([prefix + appId, ...groups, shared])]
    return mod
  })
  config = withInfoPlist(config, mod => {
    mod.modResults.SimpleChatPreviewAccessGroup = shared
    return mod
  })
  return withAppExtension(config, {
    targetName: 'SimpleChatNotificationService',
    bundleIdentifier,
    sources: ['push-previews/extension/NotificationService.swift', 'push-previews/ios/PreviewStore.swift'],
    entitlements: { [groupsKey]: [prefix + bundleIdentifier, shared] },
    infoPlist: {
      SimpleChatPreviewAccessGroup: shared,
      NSExtension: {
        NSExtensionPointIdentifier: 'com.apple.usernotifications.service',
        NSExtensionPrincipalClass: '$(PRODUCT_MODULE_NAME).NotificationService',
      },
    },
  })
}
