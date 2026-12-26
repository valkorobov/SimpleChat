import { Platform } from 'react-native'

export const isIOS = Platform.OS === 'ios'
export const isIPad = Platform.OS === 'ios' && Platform.isPad
export const isIPhone = isIOS && !isIPad
