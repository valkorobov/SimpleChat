// The iOS app and the website share an RP ID. Hosts for development and
// production are build-time settings, never supplied by a login response.
module.exports = ({ config }) => {
  const origin = process.env.SIMPLECHAT_WEB_ORIGIN || process.env.EXPO_PUBLIC_API_URL || 'https://localhost:8443'
  const rp = new URL(origin).hostname
  const mode = process.env.SIMPLECHAT_APNS_ENVIRONMENT === 'production' ? 'production' : 'development'
  return {
    ...config,
    ios: { ...config.ios, associatedDomains: ['webcredentials:' + rp] },
    plugins: [...config.plugins, ['expo-notifications', { mode }]],
  }
}
