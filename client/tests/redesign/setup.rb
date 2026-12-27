# Generate a stand-alone UI test target outside the Expo Xcode project.
require 'xcodeproj'
require 'fileutils'
sources = %w[DesignUI.swift ChatListUI.swift ThreadUI.swift MediaUI.swift SettingsUI.swift TabletUI.swift ReleaseUI.swift CacheUI.swift]
sources.each { |file| FileUtils.cp(File.join(__dir__, file), '.') }
project = Xcodeproj::Project.new('Design.xcodeproj')
target = project.new_target(:ui_test_bundle, 'DesignUI', :ios, '17.0')
target.build_configurations.each do |config|
  config.build_settings['PRODUCT_BUNDLE_IDENTIFIER'] = 'dev.simplechat.designqa'
  config.build_settings['SWIFT_VERSION'] = '5.0'
  config.build_settings['GENERATE_INFOPLIST_FILE'] = 'YES'
  config.build_settings['TARGETED_DEVICE_FAMILY'] = '1,2'
end
target.add_file_references(sources.map { |file| project.new_file(file) })
project.save
scheme = Xcodeproj::XCScheme.new
scheme.add_build_target(target)
scheme.add_test_target(target)
scheme.save_as(project.path, 'DesignUI')
