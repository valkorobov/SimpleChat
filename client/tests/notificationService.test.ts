import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { copyFileSync, mkdtempSync, readFileSync, rmSync, symlinkSync } from 'node:fs'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'

const require = createRequire(import.meta.url)
const { IOSConfig } = require('expo/config-plugins')
const plist = require('@expo/plist').default
const service = 'SimpleChatNotificationService'

test('prebuild embeds one notification service and shares only the preview keychain group',
  { skip: process.platform === 'win32' }, t => {
    const root = mkdtempSync(join(tmpdir(), 'simplechat-prebuild-'))
    t.after(() => rmSync(root, { recursive: true, force: true }))
    const client = join(import.meta.dirname, '..')
    for (const file of ['app.config.js', 'app.json', 'package.json']) {
      copyFileSync(join(client, file), join(root, file))
    }
    for (const dir of ['plugins', 'modules', 'assets', 'node_modules']) {
      symlinkSync(join(client, dir), join(root, dir), 'dir')
    }
    function generate() {
      execFileSync(process.execPath, [require.resolve('expo/bin/cli'), 'prebuild', '--platform', 'ios',
        '--no-install', '--no-clean'], {
        cwd: root, env: { ...process.env, CI: '1', EXPO_OFFLINE: '1', EXPO_NO_TELEMETRY: '1',
          SIMPLECHAT_WEB_ORIGIN: 'https://chat.test', SIMPLECHAT_IOS_ASSOCIATED_DOMAINS_MODE: '',
          SIMPLECHAT_APNS_ENVIRONMENT: 'production' },
      })
      return readFileSync(join(root, 'ios/SimpleChat.xcodeproj/project.pbxproj'), 'utf8')
    }
    const first = generate()
    assert.equal(generate(), first)
    assert.doesNotMatch(first, /= undefined;/)
    const project = IOSConfig.XcodeUtils.getPbxproj(root)
    const [, host] = IOSConfig.Target.findFirstNativeTarget(project)
    const [id, extension] = IOSConfig.Target.findNativeTargetByName(project, service)
    const objects = project.hash.project.objects
    assert.equal(IOSConfig.Target.findSignableTargets(project).length, 2)
    assert.equal(objects.PBXTargetDependency[host.dependencies[0].value].target, id)
    const embed = project.buildPhaseObject('PBXCopyFilesBuildPhase', 'Embed App Extensions')
    assert.equal(Number(embed.dstSubfolderSpec), 13)
    assert.equal(objects.PBXBuildFile[embed.files[0].value].fileRef, extension.productReference)
    const sources = project.pbxSourcesBuildPhaseObj(id).files.map(({ value }: { value: string }) =>
      IOSConfig.XcodeUtils.unquote(objects.PBXFileReference[objects.PBXBuildFile[value].fileRef].path))
    assert.deepEqual(sources, ['../modules/push-previews/extension/NotificationService.swift',
      '../modules/push-previews/ios/PreviewStore.swift'])

    const read = (file: string) => plist.parse(readFileSync(join(root, 'ios', file), 'utf8'))
    const app = read('SimpleChat/SimpleChat.entitlements')
    const appGroup = '$(AppIdentifierPrefix)dev.simplechat.mobile'
    const shared = appGroup + '.push-previews'
    assert.equal(app['aps-environment'], 'production')
    assert.deepEqual(app['com.apple.developer.associated-domains'], ['webcredentials:chat.test', 'applinks:chat.test'])
    assert.deepEqual(app['keychain-access-groups'], [appGroup, shared])
    assert.deepEqual(read(service + '/' + service + '.entitlements')['keychain-access-groups'],
      [appGroup + '.notification-service', shared])
    for (const name of ['SimpleChat', service]) {
      assert.equal(read(name + '/Info.plist').SimpleChatPreviewAccessGroup, shared)
    }
  })
