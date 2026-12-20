import { Monitor, Moon, Sun } from 'lucide-react-native'
import { Pressable, Text, View } from 'react-native'
import { useTheme, type Mode } from './theme'
import { ru } from './strings'

const icons = { system: Monitor, light: Sun, dark: Moon }
const modes: Mode[] = ['system', 'light', 'dark']

export function ThemeSwitch({ expanded = false }: { expanded?: boolean }) {
  const { mode, setMode, colors } = useTheme()
  const Icon = icons[mode]
  if (!expanded) return <Pressable
    accessibilityRole="button" accessibilityLabel={ru.theme + ', ' + ru[mode]}
    onPress={() => setMode(modes[(modes.indexOf(mode) + 1) % modes.length])}
    style={({ pressed }) => ({
      backgroundColor: pressed ? colors.sent : colors.surface, borderRadius: 22,
      width: 44, height: 44, alignItems: 'center', justifyContent: 'center',
    })}>
    <Icon color={colors.accent} size={21} />
  </Pressable>
  return <View style={{ gap: 4 }}>
    {modes.map(item => {
      const Glyph = icons[item]
      const active = item === mode
      return <Pressable key={item} accessibilityRole="radio" accessibilityState={{ checked: active }}
        onPress={() => setMode(item)}
        style={{ flexDirection: 'row', alignItems: 'center', gap: 12, borderRadius: 12,
          paddingHorizontal: 12, minHeight: 46, backgroundColor: active ? colors.sent : colors.surface }}>
        <Glyph size={20} color={colors.accent} />
        <Text style={{ color: colors.text, fontSize: 16, flex: 1 }}>{ru[item]}</Text>
        <View style={{ width: 18, height: 18, borderRadius: 9, borderWidth: active ? 5 : 1,
          borderColor: active ? colors.accent : colors.outline }} />
      </Pressable>
    })}
  </View>
}
