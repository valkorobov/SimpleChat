Pod::Spec.new do |s|
  s.name = 'SimpleChatPushPreviews'
  s.version = '1.0.0'
  s.summary = 'Local settings and notification preview keys for SimpleChat'
  s.author = 'SimpleChat'
  s.license = 'Proprietary'
  s.homepage = 'https://docs.expo.dev/modules/'
  s.source = { :path => '.' }
  s.platform = :ios, '16.4'
  s.static_framework = true
  s.source_files = '*.swift'
  s.dependency 'ExpoModulesCore'
end
