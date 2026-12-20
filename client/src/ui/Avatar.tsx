import { View, Text } from 'react-native'
import { useTheme } from './theme'

export function Avatar({ name, size = 44 }: { name: string; size?: number }) {
  const { colors } = useTheme()
  const initials = name.trim().split(/\s+/).slice(0, 2).map(part => [...part][0]).join('').toUpperCase()
  return <View accessible={false} aria-hidden style={{
    width: size, height: size, borderRadius: size / 2, alignItems: 'center',
    justifyContent: 'center', backgroundColor: colors.sent,
  }}>
    <Text numberOfLines={1} maxFontSizeMultiplier={1.3}
      style={{ color: colors.accent, fontWeight: '600', fontSize: Math.floor(size * .37) }}>
      {initials}
    </Text>
  </View>
}
