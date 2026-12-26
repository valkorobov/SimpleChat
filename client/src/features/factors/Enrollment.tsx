import { Eye, EyeOff } from 'lucide-react-native'
import { useEffect, useState } from 'react'
import { AppState, Platform, View, useWindowDimensions } from 'react-native'
import QRCode from 'react-native-qrcode-svg'
import { AppText } from '../../ui/controls'
import { space } from '../../ui/metrics'
import { useTheme } from '../../ui/theme'
import { Option } from '../groups/controls'

// Keep the provisioning URI out of the accessibility tree. Manual entry is
// an explicit choice on iOS, and gets concealed again when leaving the app.
export function Enrollment({ uri, secret }: { uri: string; secret: string }) {
  const { colors } = useTheme()
  const { width } = useWindowDimensions()
  const native = Platform.OS === 'ios'
  const [manual, setManual] = useState(!native)
  useEffect(() => {
    if (!native) return
    const sub = AppState.addEventListener('change', state => { if (state !== 'active') setManual(false) })
    return () => sub.remove()
  }, [native])
  return <View style={{ alignItems: 'center', gap: space.sm }}>
    <View accessible accessibilityRole="image" accessibilityLabel="QR-код для приложения-аутентификатора">
      <View accessibilityElementsHidden importantForAccessibility="no-hide-descendants">
        <QRCode value={uri} size={Math.max(108, Math.min(192, width - 104))} quietZone={16} />
      </View>
    </View>
    {native && <Option label={manual ? 'Скрыть секрет' : 'Показать секрет'} onPress={() => setManual(!manual)}
      icon={manual ? EyeOff : Eye} symbol={manual ? 'eye.slash' : 'eye'} />}
    {manual && <AppText selectable style={{ backgroundColor: colors.surface, padding: space.sm, textAlign: 'center',
      maxWidth: native ? undefined : '100%', fontFamily: native ? 'Menlo' : 'monospace' }}>{secret}</AppText>}
  </View>
}
