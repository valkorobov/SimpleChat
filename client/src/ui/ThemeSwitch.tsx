import { Monitor, Moon, Sun } from 'lucide-react-native'
import { View } from 'react-native'
import { IconButton, ListRow } from './controls'
import { space } from './metrics'
import { ru } from './strings'
import { useTheme, type Mode } from './theme'

const icons = {
  system: { icon: Monitor, symbol: 'circle.lefthalf.filled' },
  light: { icon: Sun, symbol: 'sun.max' },
  dark: { icon: Moon, symbol: 'moon' },
} as const
const modes: Mode[] = ['system', 'light', 'dark']

export function ThemeSwitch({ expanded = false }: { expanded?: boolean }) {
  const { mode, setMode } = useTheme()
  if (!expanded) return <IconButton {...icons[mode]} label={ru.theme + ', ' + ru[mode]}
    onPress={() => setMode(modes[(modes.indexOf(mode) + 1) % modes.length])} />
  return <View accessibilityRole="radiogroup" accessibilityLabel={ru.theme} style={{ gap: space.xs }}>
    {modes.map(item => <ListRow key={item} {...icons[item]} label={ru[item]}
      checked={item === mode} onPress={() => setMode(item)} />)}
  </View>
}
