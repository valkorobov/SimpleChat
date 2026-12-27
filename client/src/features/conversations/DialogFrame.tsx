import { ChevronLeft, X } from 'lucide-react-native'
import { useCallback, useState, type ComponentProps, type Ref } from 'react'
import { ScrollView, View, type ScrollViewInstance } from 'react-native'
import type { Chat } from '../../api/chat'
import { Avatar } from '../../ui/Avatar'
import { AppText, IconButton } from '../../ui/controls'
import { DialogBack } from '../../ui/dialogStep'
import { space } from '../../ui/metrics'
import { Menu, Panel } from '../../ui/platform'
import type { MenuAnchor } from '../../ui/platformTypes'
import type { PhoneSheet } from '../../ui/Sheet'
import { ru } from '../../ui/strings'
import { CallBar } from '../calls'

type Props = ComponentProps<typeof PhoneSheet> & {
  anchor?: MenuAnchor
  row?: Chat
  backLabel?: string
  detailInset: number
  scroll: Ref<ScrollViewInstance>
}

// Keep one browser dialog while changing its page. Only the scrollable body
// resets so the browser retains the opening control for focus restoration.
export function DialogFrame({ pages, back, close, anchor, row, backLabel, detailInset, scroll }: Props) {
  const { key, title, content } = pages.at(-1)!
  const [steps, setSteps] = useState<(() => void)[]>([])
  const register = useCallback((cancel: () => void) => {
    setSteps(stack => [...stack, cancel])
    return () => setSteps(stack => stack.filter(step => step !== cancel))
  }, [])
  const stepBack = steps.at(-1)
  return <Menu onBack={stepBack ?? back} onClose={close} title={row ? ru.chatActions : title}
    page={key} anchor={anchor} detailInset={detailInset}>
    <Panel style={{ width: '100%', flexShrink: 1, padding: space.sm, gap: space.xs }}>
      <View {...{ dataSet: { sc: 'dialog-header' } }}
        style={{ flexDirection: 'row', alignItems: 'center', gap: space.sm, paddingLeft: backLabel ? 0 : space.sm }}>
        {!!backLabel && <IconButton onPress={stepBack ?? back} icon={ChevronLeft} label={stepBack ? 'Назад' : backLabel} />}
        {row && <Avatar name={row.title} size={36} chat={row} />}
        <AppText variant={anchor ? 'headline' : 'title'} accessibilityRole="header"
          numberOfLines={row ? 1 : undefined} style={{ flex: 1 }}>
          {row ? row.title : title}
        </AppText>
        <IconButton onPress={close} icon={X} label={ru.close} />
      </View>
      <CallBar inside />
      <ScrollView key={key} ref={scroll} keyboardShouldPersistTaps="handled" style={{ flexGrow: 0 }}
        contentContainerStyle={{ padding: anchor ? space.xs : space.md }}>
        <DialogBack.Provider value={register}>{content}</DialogBack.Provider>
      </ScrollView>
    </Panel>
  </Menu>
}
