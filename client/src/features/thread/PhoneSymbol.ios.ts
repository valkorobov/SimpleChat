import { requireOptionalNativeModule } from 'expo'
import { SymbolView } from 'expo-symbols'
import { isIPhone } from '../../platform/iphone'

export const PhoneSymbol = isIPhone && requireOptionalNativeModule('SymbolModule') ? SymbolView : null
