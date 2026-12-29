Pod::Spec.new do |s|
  s.name = 'SimpleChatCalls'
  s.version = '1.0.0'
  s.summary = 'Native voice and video calling for SimpleChat'
  s.author = 'SimpleChat'
  s.license = 'Proprietary'
  s.homepage = 'https://docs.expo.dev/modules/'
  s.source = { :path => '.' }
  s.platform = :ios, '16.4'
  s.static_framework = true
  s.source_files = '*.swift'
  s.frameworks = 'PushKit', 'CallKit', 'AVFoundation', 'AVKit', 'CoreImage', 'Vision', 'Security'
  s.dependency 'ExpoModulesCore'
  s.dependency 'SimpleChatCallActivities'
  s.dependency 'JitsiWebRTC', '155.0.1'
end
