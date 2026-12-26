import { Monitor, Moon, Sun } from 'lucide-react-native'
import { Platform, View, type KeyDownEvent } from 'react-native'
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
  function navigate(event: KeyDownEvent) {
    const { key, altKey, ctrlKey, metaKey } = event.nativeEvent
    if (altKey || ctrlKey || metaKey || !(event.currentTarget instanceof HTMLElement)) return
    const next = key === 'ArrowDown' || key === 'ArrowRight'
    const previous = key === 'ArrowUp' || key === 'ArrowLeft'
    if (!next && !previous && key !== ' ') return
    const radios = [...event.currentTarget.querySelectorAll<HTMLElement>('[role="radio"]')]
    const index = radios.findIndex(radio => radio === document.activeElement)
    if (index < 0) return
    event.preventDefault()
    const offset = next ? 1 : previous ? -1 : 0
    const target = (index + offset + modes.length) % modes.length
    radios[target].focus()
    if (modes[target] !== mode) setMode(modes[target])
  }
  return <View accessibilityRole="radiogroup" accessibilityLabel={ru.theme} style={{ gap: space.xs }}
    onKeyDown={Platform.OS === 'web' ? navigate : undefined}>
    {modes.map(item => <ListRow key={item} {...icons[item]} label={ru[item]}
      checked={item === mode} onPress={() => setMode(item)} />)}
  </View>
}
