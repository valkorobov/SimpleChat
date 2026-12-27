import { useHeaderHeight } from 'expo-router/react-navigation'
import { useContext } from 'react'
import { View } from 'react-native'
import type { Chat, History } from '../../api/chat'
import { Center, Loading } from '../../ui/controls'
import { ru } from '../../ui/strings'
import { CachedPane } from '../chatContext'
import type { Anchor } from '../thread/geometry'
import { PhoneToolbar } from '../thread/PhoneHeader'
import { strings } from '../thread/strings'
import { local, savedSelection } from './content'
import { MediaOwner } from './MediaOwner'
import { ReadOnlyComposer, SavedFeed } from './SavedFeed'

export function SavedThread({ id, back }: { id: string; back: () => void }) {
  const pane = useContext(CachedPane)
  if (!pane) return null
  const { snapshot, selected, saved, loading, owner, positions } = pane.local
  const active = savedSelection(snapshot.list, selected, saved?.history)
  // Keep the destination of an external link until the list is verified.
  // A URL by itself must never trigger a disk read or reveal a chat title.
  if (!active || active.chat.chat_id !== id) {
    return <Center text={local.missing} action={{ label: ru.back, onPress: back }} />
  }
  return <WaitingHistory key={active.chat.membership_id} chat={active.chat} positions={positions}
    accountId={owner.accountId} history={active.history} loading={loading} back={back} />
}

export function WaitingHistory({ chat, accountId, history, positions, loading, back }: {
  chat: Chat; accountId: string; history?: History; loading?: boolean; positions: Map<string, Anchor>; back: () => void
}) {
  const top = useHeaderHeight()
  const access = useContext(MediaOwner)
  const emptySaved = chat.kind === 'saved' && history && !history.has_more && history.items.every(row => row.deleted_at)
  return <View style={{ flex: 1, paddingTop: top }} testID={access?.readOnly ? 'offline-thread' : 'waiting-history'}>
    <MediaOwner.Provider value={access && { owner: access.owner, readOnly: true }}>
      <PhoneToolbar back={back} />
      {history?.items.length && !emptySaved
        ? <SavedFeed chat={chat} accountId={accountId} history={history} positions={positions} />
        : <>
          {loading ? <Loading text={strings.loading} fill /> : <Center text={emptySaved ? strings.savedEmpty : history ? ru.noMessages : local.missing} />}
          <ReadOnlyComposer blocked={chat.blocked} />
        </>}
    </MediaOwner.Provider>
  </View>
}
