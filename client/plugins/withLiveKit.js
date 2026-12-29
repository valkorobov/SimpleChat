const { withPodfile } = require('expo/config-plugins')

// LiveKit publishes its Swift SDK and the prefixed WebRTC binary in its own
// specs repository. Resolve all other pods from the existing CDN first.
module.exports = config => withPodfile(config, config => {
  const source = "source 'https://github.com/livekit/podspecs.git'"
  const file = config.modResults
  if (!file.contents.includes(source)) {
    file.contents = "source 'https://cdn.cocoapods.org/'\n" + source + '\n' + file.contents
  }
  return config
})
