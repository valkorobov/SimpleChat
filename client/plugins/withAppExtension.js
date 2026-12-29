const fs = require('node:fs')
const path = require('node:path')
const plist = require('@expo/plist').default
const { IOSConfig, withXcodeProject } = require('expo/config-plugins')
const { Target, XcodeUtils, Version } = IOSConfig

function createExtension(project, hostId, { targetName, sources, sharedSources = [], entitlements }) {
  const objects = project.hash.project.objects
  const host = objects.PBXNativeTarget[hostId]
  // node-xcode only creates the target dependency if these sections already exist.
  objects.PBXTargetDependency ??= {}
  objects.PBXContainerItemProxy ??= {}
  const { uuid, pbxNativeTarget } = project.addTarget(targetName, 'app_extension')
  const { uuid: group, pbxGroup } = project.addPbxGroup([], targetName, '""')
  project.addToPbxGroup(group, project.getFirstProject().firstProject.mainGroup)
  project.addBuildPhase([], 'PBXSourcesBuildPhase', 'Sources', uuid)
  project.addBuildPhase([], 'PBXFrameworksBuildPhase', 'Frameworks', uuid)
  for (const source of [...sources, ...sharedSources]) {
    const file = project.addSourceFile('../modules/' + source, { target: uuid }, group)
    if (sharedSources.includes(source)) {
      // The app and extension compile one source file with different flags.
      // Keep a single PBXFileReference and one build file per target.
      const appFile = { ...file, uuid: project.generateUuid(), target: hostId }
      project.addToPbxBuildFileSection(appFile)
      project.addToPbxSourcesBuildPhase(appFile)
    }
  }
  project.addFile(targetName + '/Info.plist', group)
  if (entitlements) {
    project.addFile(targetName + '/' + targetName + '.entitlements', group, { lastKnownFileType: 'text.plist.entitlements' })
  }
  // Expo's project writer otherwise serializes missing type/encoding fields as
  // the literal string "undefined", which overrides Xcode's Swift file type.
  for (const id of [pbxNativeTarget.productReference, ...pbxGroup.children.map(file => file.value)]) {
    const ref = objects.PBXFileReference[id]
    for (const key of Object.keys(ref)) if (ref[key] === undefined) delete ref[key]
  }

  // addTarget appended a copy phase. Embed all extensions together before the
  // React Native and CocoaPods scripts to avoid a cycle with the app Info.plist.
  const embed = host.buildPhases.pop()
  const phases = objects.PBXCopyFilesBuildPhase
  const existing = project.buildPhaseObject('PBXCopyFilesBuildPhase', 'Embed App Extensions', hostId)
  if (existing) {
    existing.files.push(...phases[embed.value].files)
    delete phases[embed.value]
    delete phases[embed.value + '_comment']
  } else {
    embed.comment = 'Embed App Extensions'
    phases[embed.value + '_comment'] = embed.comment
    phases[embed.value].name = '"Embed App Extensions"'
    const resources = host.buildPhases.findIndex(phase => objects.PBXResourcesBuildPhase[phase.value])
    host.buildPhases.splice(resources + 1, 0, embed)
  }
  return pbxNativeTarget
}

function configureTarget(project, options) {
  const { targetName, bundleIdentifier, entitlements, buildSettings } = options
  const [hostId, host] = Target.findFirstNativeTarget(project)
  const existing = Target.getNativeTargets(project).find(([, target]) =>
    XcodeUtils.unquote(target.name) === targetName)
  const extension = existing ? existing[1] : createExtension(project, hostId, options)
  for (const [, build] of XcodeUtils.getBuildConfigurationsForListId(project, extension.buildConfigurationList)) {
    const [, app] = XcodeUtils.getBuildConfigurationForListIdAndName(project, {
      configurationListId: host.buildConfigurationList, buildConfiguration: build.name,
    })
    const settings = build.buildSettings
    settings.APPLICATION_EXTENSION_API_ONLY = 'YES'
    if (entitlements) settings.CODE_SIGN_ENTITLEMENTS = targetName + '/' + targetName + '.entitlements'
    settings.INFOPLIST_FILE = targetName + '/Info.plist'
    settings.PRODUCT_BUNDLE_IDENTIFIER = bundleIdentifier
    settings.SKIP_INSTALL = 'YES'
    for (const key of ['DEVELOPMENT_TEAM', 'IPHONEOS_DEPLOYMENT_TARGET', 'TARGETED_DEVICE_FAMILY', 'SWIFT_VERSION']) {
      if (app.buildSettings[key]) settings[key] = app.buildSettings[key]
    }
    Object.assign(settings, buildSettings)
  }
}

module.exports = function withAppExtension(config, options) {
  const { targetName, bundleIdentifier, entitlements, infoPlist } = options
  // EAS needs to provision this target before prebuild creates the Xcode project.
  const extra = config.extra ??= {}
  const eas = extra.eas ??= {}
  const build = eas.build ??= {}
  const experimental = build.experimental ??= {}
  const ios = experimental.ios ??= {}
  ios.appExtensions = [
    ...(ios.appExtensions ?? []).filter(entry => entry.targetName !== targetName),
    { targetName, bundleIdentifier, entitlements: entitlements ?? {} },
  ]

  return withXcodeProject(config, mod => {
    const directory = path.join(mod.modRequest.platformProjectRoot, targetName)
    fs.mkdirSync(directory, { recursive: true })
    if (entitlements) fs.writeFileSync(path.join(directory, targetName + '.entitlements'), plist.build(entitlements))
    fs.writeFileSync(path.join(directory, 'Info.plist'), plist.build({
      CFBundleDisplayName: 'SimpleChat',
      CFBundleExecutable: '$(EXECUTABLE_NAME)',
      CFBundleIdentifier: '$(PRODUCT_BUNDLE_IDENTIFIER)',
      CFBundleInfoDictionaryVersion: '6.0',
      CFBundleName: '$(PRODUCT_NAME)',
      CFBundlePackageType: 'XPC!',
      CFBundleShortVersionString: Version.getVersion(mod),
      CFBundleVersion: Version.getBuildNumber(mod),
      ...infoPlist,
    }))
    configureTarget(mod.modResults, options)
    return mod
  })
}
