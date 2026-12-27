import { Search, X } from 'lucide-react-native'
import { useEffect, useRef, useState } from 'react'
import { Pressable, StyleSheet, View } from 'react-native'
import type { Chat, Message } from '../../api/chat'
import { Avatar } from '../../ui/Avatar'
import { Action, AppText, Field, IconButton } from '../../ui/controls'
import { space } from '../../ui/metrics'
import { useTheme } from '../../ui/theme'
import { useChats, useSelectChat } from '../chatContext'
import { clock } from '../voice/model'
import { HeaderLine, useOrigins } from './Origins'

export function ForwardPicker({ source, row }: { source: Chat; row: Message }) {
  const { session, chats, forward, show, online, reconnecting, chatsError, forwardingEnabled, leaveVoice } = useChats()
  const { colors } = useTheme()
  const { entries, watch } = useOrigins()
  const [query, search] = useState('')
  const [choice, choose] = useState<string>()
  const [expanded, expand] = useState(false)
  const [error, fail] = useState(false)
  const submitted = useRef(false)
  const [version] = useState(row.content_version)
  const copy = !!row.forwarded_from
  useEffect(() => copy ? watch(row.message_id) : undefined, [copy, watch, row.message_id])
  const offline = !online || reconnecting || !!chatsError
  const title = offline ? undefined : copy ? entries?.get(row.message_id)?.group_title : source.kind === 'group' ? source.title : undefined
  const author = row.forwarded_from?.author_display_name ?? row.author?.display_name ??
    (row.sender_id === session.profile.account_id ? session.profile.display_name : source.peer?.display_name ?? 'Участник')
  const media = row.attachment
  const summary = media?.voice ? 'Голосовое сообщение · ' + clock(media.duration ?? 0)
    : row.kind === 'sticker' ? 'Стикер' : media?.name
  const available = chats.filter(chat => !chat.hidden && !chat.blocked && chat.chat_id !== source.chat_id)
  const term = query.trim().toLowerCase()
  const matches = available.filter(chat =>
    [chat.title, chat.peer?.display_name, chat.peer && '@' + chat.peer.username].some(value => value?.toLowerCase().includes(term)))
  const target = matches.find(chat => chat.membership_id === choice)
  const changed = version !== row.content_version
  const disabled = changed || offline || source.blocked || !forwardingEnabled || !!leaveVoice.current
  function confirm() {
    if (!target || disabled || submitted.current || leaveVoice.current) return
    submitted.current = true
    if (forward(source, row, target)) show(null)
    else { submitted.current = false; fail(true) }
  }
  return <View style={styles.picker}>
    {!target && <Field search icon={Search} symbol="magnifyingglass" label="Поиск чата" placeholder="Название, имя или @username"
      value={query} onChangeText={value => { search(value); choose(undefined) }} autoCapitalize="none" autoCorrect={false} />}
    {!matches.length && <AppText tone="secondary">{available.length ? 'Чаты не найдены' :
      'Для пересылки нужен другой доступный чат.'}</AppText>}
    {target && <View style={[styles.preview, { backgroundColor: colors.canvas }]}>
      <View style={styles.row}>
        <Avatar chat={target} name={target.title} size={38} />
        <View style={{ flex: 1 }}>
          <AppText variant="callout" numberOfLines={1} style={styles.strong}>Кому · {target.title}</AppText>
          <AppText variant="caption" tone="secondary">
            {target.peer ? '@' + target.peer.username : 'Группа · ' + target.members_count}
          </AppText>
        </View>
        <Pressable accessibilityRole="button" onPress={() => choose(undefined)}>
          <AppText tone="accent" variant="callout">Изменить</AppText>
        </Pressable>
      </View>
      <HeaderLine author={author} title={title} />
      {!!summary && <AppText variant="callout" numberOfLines={2}>{summary}</AppText>}
      {!!row.text && <AppText numberOfLines={expanded ? undefined : 3}>{row.text}</AppText>}
      {(row.text.length > 80 || row.text.includes('\n')) && <Pressable accessibilityRole="button" onPress={() => expand(!expanded)}>
        <AppText tone="accent" variant="callout">{expanded ? 'Свернуть' : 'Показать полностью'}</AppText>
      </Pressable>}
    </View>}
    {(disabled || error) && <AppText tone="danger" accessibilityRole="alert">
      {changed ? 'Сообщение изменилось. Откройте пересылку заново.' : offline ? 'Нет соединения' :
        error ? 'Не удалось добавить сообщение в очередь.' : 'Пересылка недоступна'}
    </AppText>}
    {target && <Action label="Переслать" disabled={disabled} onPress={confirm} />}
    {!target && [false, true].map(archived => {
      const rows = matches.filter(chat => chat.archived === archived)
      if (!rows.length) return null
      return <View key={String(archived)}>
        {archived && <AppText variant="caption" tone="secondary" accessibilityRole="header">Архив</AppText>}
        {rows.map(chat => {
          const detail = chat.peer ? '@' + chat.peer.username : 'Группа · ' + chat.members_count
          return <Pressable key={chat.membership_id} accessibilityRole="button"
            accessibilityLabel={chat.title + ', ' + detail} onPress={() => { choose(chat.membership_id); fail(false) }}
            style={({ pressed }) => [styles.row, { backgroundColor: pressed ? colors.pressed : undefined }]}>
            <Avatar chat={chat} name={chat.title} size={38} />
            <View style={{ flex: 1 }}>
              <AppText numberOfLines={1} style={styles.strong}>{chat.title}</AppText>
              <AppText variant="caption" tone="secondary">{detail}</AppText>
            </View>
          </Pressable>
        })}
      </View>
    })}
  </View>
}

export function TransferNotice() {
  const { chat, chats, transfer, retryTransfer, dismissTransfer, online } = useChats()
  const { unavailable } = useOrigins()
  const select = useSelectChat()
  useEffect(() => {
    if (transfer?.state !== 'sent') return
    const timer = setTimeout(dismissTransfer, 6000)
    return () => clearTimeout(timer)
  }, [transfer, dismissTransfer])
  if (unavailable) return <AppText accessibilityRole="alert" style={styles.notice}>Исходное сообщение недоступно</AppText>
  if (!transfer || chat?.membership_id !== transfer.source) return null
  const { state, error } = transfer
  const target = chats.find(row => row.membership_id === transfer.target.membership_id)
  const label = error ?? (state === 'preparing' ? 'Готовим вложение…' : state === 'sending' ? 'Отправляем…'
    : state === 'sent' ? 'Переслано в «' + transfer.target.title + '»' : 'Не удалось переслать сообщение')
  return <View style={styles.row}>
    <AppText accessibilityLiveRegion="polite" variant="callout" style={{ flex: 1 }}>{label}</AppText>
    {state === 'sent' && target && <Pressable accessibilityRole="button" onPress={() => { dismissTransfer(); select(target) }}>
      <AppText tone="accent">Открыть</AppText>
    </Pressable>}
    {state === 'failed' && online && !error && <Pressable accessibilityRole="button" onPress={retryTransfer}>
      <AppText tone="accent">Повторить</AppText>
    </Pressable>}
    <IconButton label="Скрыть" icon={X} symbol="xmark" onPress={dismissTransfer} />
  </View>
}

const styles = StyleSheet.create({
  picker: { gap: space.md },
  preview: { padding: space.md, borderRadius: space.md, gap: space.xs },
  strong: { fontWeight: '600' },
  row: { flexDirection: 'row', alignItems: 'center', gap: space.md, padding: space.sm, borderRadius: space.md },
  notice: { padding: space.md, textAlign: 'center' },
})
