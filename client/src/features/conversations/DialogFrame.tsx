import { ChevronLeft, X } from 'lucide-react-native'
import type { ComponentProps, Ref } from 'react'
import { ScrollView, View, type ScrollViewInstance } from 'react-native'
import type { Chat } from '../../api/chat'
import { Avatar } from '../../ui/Avatar'
import { AppText, IconButton } from '../../ui/controls'
import { space } from '../../ui/metrics'
import { Menu, Panel } from '../../ui/platform'
import type { MenuAnchor } from '../../ui/platformTypes'
import type { PhoneSheet } from '../../ui/Sheet'
import { ru } from '../../ui/strings'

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
  return <Menu onBack={back} onClose={close} title={row ? ru.chatActions : title}
    page={key} anchor={anchor} detailInset={detailInset}>
    <Panel style={{ width: '100%', flexShrink: 1, padding: space.sm, gap: space.xs }}>
      <View {...{ dataSet: { sc: 'dialog-header' } }}
        style={{ flexDirection: 'row', alignItems: 'center', gap: space.sm, paddingLeft: backLabel ? 0 : space.sm }}>
        {!!backLabel && <IconButton onPress={back} icon={ChevronLeft} label={backLabel} />}
        {row && <Avatar name={row.title} size={36} chat={row} />}
        <AppText variant={anchor ? 'headline' : 'title'} accessibilityRole="header"
          numberOfLines={row ? 1 : undefined} style={{ flex: 1 }}>
          {row ? row.title : title}
        </AppText>
        <IconButton onPress={close} icon={X} label={ru.close} />
      </View>
      <ScrollView key={key} ref={scroll} keyboardShouldPersistTaps="handled" style={{ flexGrow: 0 }}
        contentContainerStyle={{ padding: anchor ? space.xs : space.md }}>
        {content}
      </ScrollView>
    </Panel>
  </Menu>
}
