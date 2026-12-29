// The iOS app and the website share an RP ID. Hosts for development and
// production are build-time settings, never supplied by a login response.
module.exports = ({ config }) => {
  const site = new URL(process.env.SIMPLECHAT_WEB_ORIGIN || process.env.EXPO_PUBLIC_API_URL || 'https://localhost:8443')
  const developer = process.env.SIMPLECHAT_IOS_ASSOCIATED_DOMAINS_MODE === 'developer'
  if (developer && (site.protocol !== 'https:' || site.port || !site.hostname.includes('.') ||
    /^[.0-9]+$/.test(site.hostname) || process.env.SIMPLECHAT_APNS_ENVIRONMENT === 'production')) {
    throw new Error('Для Associated Domains Development нужен тестовый HTTPS-домен на порту 443 и профиль разработки.')
  }
  const associatedDomains = ['webcredentials', 'applinks'].map(service =>
    service + ':' + site.hostname + (developer ? '?mode=developer' : ''))
  const mode = process.env.SIMPLECHAT_APNS_ENVIRONMENT === 'production' ? 'production' : 'development'
  return {
    ...config,
    extra: { ...config.extra, passkeyOrigin: site.origin },
    ios: {
      ...config.ios, associatedDomains,
      infoPlist: {
        ...config.ios.infoPlist,
        ...(process.env.EXPO_PUBLIC_CALL_BLUR === '0' && { SimpleChatDisableCallBlur: true }),
      },
    },
    plugins: [...config.plugins, ['expo-sqlite', { ios: { useSQLCipher: true } }],
      ['expo-notifications', { mode }], './plugins/withNotificationService', './plugins/withCallActivities',
      './plugins/withLiveKit'],
  }
}
