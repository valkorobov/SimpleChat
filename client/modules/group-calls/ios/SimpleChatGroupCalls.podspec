Pod::Spec.new do |s|
  s.name = 'SimpleChatGroupCalls'
  s.version = '1.0.0'
  s.summary = 'Group media sessions and previews for SimpleChat'
  s.author = 'SimpleChat'
  s.license = 'Proprietary'
  s.homepage = 'https://github.com/livekit/client-sdk-swift'
  s.source = { :path => '.' }
  s.platform = :ios, '16.4'
  s.static_framework = true
  s.source_files = '*.swift'
  s.frameworks = 'AVFoundation', 'AVKit', 'UIKit'
  s.dependency 'ExpoModulesCore'
  s.dependency 'SimpleChatCallActivities'
  s.dependency 'LiveKitClient-XCFramework', '2.21.0'
end
