Pod::Spec.new do |s|
  s.name = 'SimpleChatCallActivities'
  s.version = '1.0.0'
  s.summary = 'Local call controls and admission updates for SimpleChat'
  s.author = 'SimpleChat'
  s.license = 'Proprietary'
  s.homepage = 'https://docs.expo.dev/modules/'
  s.source = { :path => '.' }
  s.platform = :ios, '16.4'
  s.static_framework = true
  s.source_files = '*.swift'
  s.frameworks = 'ActivityKit', 'UIKit'
  s.dependency 'ExpoModulesCore'
end
