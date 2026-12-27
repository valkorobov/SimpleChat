import { recordLabel } from '../voice/VoiceControls'
import { Folder, Images, Mic, Paperclip } from 'lucide-react-native'
import { useEffect, useRef, useState } from 'react'
import { ActionSheetIOS, AppState, findNodeHandle, type ViewInstance } from 'react-native'
import { isIOS, isIPad } from '../../platform/apple'
import type { FileSource } from '../../sync/media'
import { IconButton, ListRow, Separator } from '../../ui/controls'
import { Menu } from '../../ui/platform'
import { PhoneSheet } from '../../ui/Sheet'
import { useTheme } from '../../ui/theme'
import { Section } from '../groups/controls'
import { media } from './strings'

export function AttachButton({ pick, onChoosing, onOpen, record }: {
  record?: () => void
  pick: (source?: FileSource) => Promise<void>
  onChoosing: (open: boolean) => void
  onOpen: () => void
}) {
  const [presenting, setPresenting] = useState(false)
  const [visible, setVisible] = useState(false)
  const { colors, scheme } = useTheme()
  const sourceButton = useRef<ViewInstance>(null)
  const choice = useRef<FileSource | 'record' | undefined>(undefined)
  const mounted = useRef(false)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  function choose(source?: FileSource | 'record') {
    choice.current = source
    setVisible(false)
  }

  // UIKit must finish releasing the source sheet before presenting the Photos
  // or Files picker. Keep read receipts paused through both presentations.
  function dismissed() {
    if (!mounted.current) return
    setPresenting(false)
    const source = choice.current
    choice.current = undefined
    if (!source || AppState.currentState !== 'active') return onChoosing(false)
    if (source === 'record') {
      onChoosing(false)
      record?.()
      return
    }
    void pick(source).finally(() => onChoosing(false))
  }

  return <>
    <IconButton ref={sourceButton} icon={Paperclip} symbol="plus" label={media.attach} onPress={() => {
      onOpen()
      onChoosing(true)
      if (!isIOS && !record) {
        void pick().finally(() => onChoosing(false))
        return
      }
      const anchor = isIPad && findNodeHandle(sourceButton.current)
      if (anchor) {
        ActionSheetIOS.showActionSheetWithOptions({
          anchor, options: [media.photos, media.files, ...(record ? [recordLabel] : []), media.cancel], cancelButtonIndex: record ? 3 : 2,
          tintColor: colors.accent, userInterfaceStyle: scheme,
        }, index => {
          choice.current = index === 0 ? 'library' : index === 1 ? 'documents' : index === 2 && record ? 'record' : undefined
          dismissed()
        })
        return
      }
      setPresenting(true)
      setVisible(true)
    }} />
    {!isIOS && presenting && <Menu page="attach" title={media.attach} onClose={dismissed} onBack={dismissed}
      anchor={{ element: sourceButton.current as unknown as HTMLElement }}>
      <ListRow icon={Folder} symbol="folder" label={media.files} onPress={() => {
        dismissed()
        void pick()
      }} />
      <Separator />
      <ListRow icon={Mic} symbol="mic" label={recordLabel} onPress={() => {
        choice.current = 'record'
        dismissed()
      }} />
    </Menu>}
    {isIOS && presenting && <PhoneSheet size="compact" visible={visible} hidden={false}
      close={() => choose()} back={() => choose()} onDismiss={dismissed}
      pages={[{ key: 'source', title: media.attach, content: <Section>
        {record && <><ListRow icon={Mic} symbol="mic" label={recordLabel} onPress={() => choose('record')} /><Separator /></>}
        <ListRow icon={Images} symbol="photo.on.rectangle" label={media.photos} subtitle={media.libraryHint}
          onPress={() => choose('library')} />
        <Separator />
        <ListRow icon={Folder} symbol="folder" label={media.files} subtitle={media.documentsHint}
          onPress={() => choose('documents')} />
      </Section> }]} />}
  </>
}
