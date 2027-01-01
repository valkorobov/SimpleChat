Pod::Spec.new do |s|
  s.name = 'SimpleChatTinyASR'
  s.version = '1.0.0'
  s.summary = 'On-device voice message transcription for SimpleChat'
  s.author = 'SimpleChat'
  s.license = 'Proprietary'
  s.homepage = 'https://docs.expo.dev/modules/'
  s.source = { :path => '.' }
  s.platform = :ios, '16.4'
  s.static_framework = true
  s.source_files = '*.swift'
  s.frameworks = 'AudioToolbox', 'UIKit'
  s.dependency 'ExpoModulesCore'

  # A build without the optional runtime advertises no local recognition.
  if %w[SimpleChatASR.xcframework model.tzf vad.onnx].all? { |file| File.exist?(File.join(__dir__, 'runtime', file)) }
    s.vendored_frameworks = 'runtime/SimpleChatASR.xcframework'
    s.resource_bundles = {
      'SimpleChatASRResources' => ['runtime/model.tzf', 'runtime/vad.onnx', 'runtime/*LICENSE*', 'runtime/*NOTICE*']
    }
    s.pod_target_xcconfig = { 'SWIFT_ACTIVE_COMPILATION_CONDITIONS' => '$(inherited) SIMPLECHAT_LOCAL_ASR' }
  end
end
