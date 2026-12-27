const fs = require('node:fs')
const path = require('node:path')
const plist = require('@expo/plist').default
const { IOSConfig, withEntitlementsPlist, withInfoPlist, withXcodeProject } = require('expo/config-plugins')

const targetName = 'SimpleChatNotificationService'
const groupsKey = 'keychain-access-groups'
const prefix = '$(AppIdentifierPrefix)'
const { Target, XcodeUtils, Version } = IOSConfig

function createService(project, host) {
  const objects = project.hash.project.objects
  // node-xcode only creates the target dependency if these sections already exist.
  objects.PBXTargetDependency ??= {}
  objects.PBXContainerItemProxy ??= {}
  const { uuid, pbxNativeTarget } = project.addTarget(targetName, 'app_extension')
  const { uuid: group, pbxGroup } = project.addPbxGroup([], targetName, '""')
  project.addToPbxGroup(group, project.getFirstProject().firstProject.mainGroup)
  project.addBuildPhase([], 'PBXSourcesBuildPhase', 'Sources', uuid)
  project.addBuildPhase([], 'PBXFrameworksBuildPhase', 'Frameworks', uuid)
  for (const file of ['extension/NotificationService.swift', 'ios/PreviewStore.swift']) {
    project.addSourceFile('../modules/push-previews/' + file, { target: uuid }, group)
  }
  project.addFile(targetName + '/Info.plist', group)
  project.addFile(targetName + '/' + targetName + '.entitlements', group, { lastKnownFileType: 'text.plist.entitlements' })
  // Expo's project writer otherwise serializes missing type/encoding fields as
  // the literal string "undefined", which overrides Xcode's Swift file type.
  for (const id of [pbxNativeTarget.productReference, ...pbxGroup.children.map(file => file.value)]) {
    const ref = objects.PBXFileReference[id]
    for (const key of Object.keys(ref)) if (ref[key] === undefined) delete ref[key]
  }

  // addTarget appended the embed phase. Copy the extension before the React Native
  // and CocoaPods scripts to avoid a build cycle involving the host's Info.plist.
  const embed = host.buildPhases.pop()
  embed.comment = 'Embed App Extensions'
  objects.PBXCopyFilesBuildPhase[embed.value + '_comment'] = embed.comment
  objects.PBXCopyFilesBuildPhase[embed.value].name = '"Embed App Extensions"'
  const resources = host.buildPhases.findIndex(phase => objects.PBXResourcesBuildPhase[phase.value])
  host.buildPhases.splice(resources + 1, 0, embed)
  return pbxNativeTarget
}

function configureTarget(project, bundleIdentifier) {
  const [, host] = Target.findFirstNativeTarget(project)
  const existing = Target.getNativeTargets(project).find(([, target]) =>
    XcodeUtils.unquote(target.name) === targetName)
  const service = existing ? existing[1] : createService(project, host)
  for (const [, build] of XcodeUtils.getBuildConfigurationsForListId(project, service.buildConfigurationList)) {
    const [, app] = XcodeUtils.getBuildConfigurationForListIdAndName(project, {
      configurationListId: host.buildConfigurationList, buildConfiguration: build.name,
    })
    const settings = build.buildSettings
    settings.APPLICATION_EXTENSION_API_ONLY = 'YES'
    settings.CODE_SIGN_ENTITLEMENTS = targetName + '/' + targetName + '.entitlements'
    settings.INFOPLIST_FILE = targetName + '/Info.plist'
    settings.PRODUCT_BUNDLE_IDENTIFIER = bundleIdentifier
    settings.SKIP_INSTALL = 'YES'
    for (const key of ['DEVELOPMENT_TEAM', 'IPHONEOS_DEPLOYMENT_TARGET', 'TARGETED_DEVICE_FAMILY', 'SWIFT_VERSION']) {
      if (app.buildSettings[key]) settings[key] = app.buildSettings[key]
    }
  }
}

module.exports = function withNotificationService(config) {
  const appId = config.ios.bundleIdentifier
  const bundleIdentifier = appId + '.notification-service'
  const shared = prefix + appId + '.push-previews'
  const entitlements = { [groupsKey]: [prefix + bundleIdentifier, shared] }

  // EAS needs to provision this target before prebuild creates the Xcode project.
  const extra = config.extra ??= {}
  const eas = extra.eas ??= {}
  const build = eas.build ??= {}
  const experimental = build.experimental ??= {}
  const ios = experimental.ios ??= {}
  ios.appExtensions = [
    ...(ios.appExtensions ?? []).filter(entry => entry.targetName !== targetName),
    { targetName, bundleIdentifier, entitlements },
  ]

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
  return withXcodeProject(config, mod => {
    const directory = path.join(mod.modRequest.platformProjectRoot, targetName)
    fs.mkdirSync(directory, { recursive: true })
    fs.writeFileSync(path.join(directory, targetName + '.entitlements'), plist.build(entitlements))
    fs.writeFileSync(path.join(directory, 'Info.plist'), plist.build({
      CFBundleDisplayName: 'SimpleChat',
      CFBundleExecutable: '$(EXECUTABLE_NAME)',
      CFBundleIdentifier: '$(PRODUCT_BUNDLE_IDENTIFIER)',
      CFBundleInfoDictionaryVersion: '6.0',
      CFBundleName: '$(PRODUCT_NAME)',
      CFBundlePackageType: 'XPC!',
      CFBundleShortVersionString: Version.getVersion(mod),
      CFBundleVersion: Version.getBuildNumber(mod),
      SimpleChatPreviewAccessGroup: shared,
      NSExtension: {
        NSExtensionPointIdentifier: 'com.apple.usernotifications.service',
        NSExtensionPrincipalClass: '$(PRODUCT_MODULE_NAME).NotificationService',
      },
    }))
    configureTarget(mod.modResults, bundleIdentifier)
    return mod
  })
}
