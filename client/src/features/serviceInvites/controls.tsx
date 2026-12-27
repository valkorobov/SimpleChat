import type { ReactNode } from 'react'
import { Pressable, View } from 'react-native'
import type { InviteAccess } from '../../api/serviceInvites'
import { Action, AppText, Field, Loading, Notice, StatusText } from '../../ui/controls'
import { radius, space, target } from '../../ui/metrics'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { Label, Note } from '../groups/controls'
import type { useInviteCommand, useInvitePages } from './queries'
import { inviteError, s } from './strings'

export function Quota({ data }: { data: Pick<InviteAccess, 'quota' | 'available' | 'reserved' | 'used'> }) {
  if (data.quota === null || data.available === null) return null
  return <View style={{ gap: space.xs }}>
    <Label>{s.available(data.available, data.quota)}</Label>
    <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: space.md }}>
      <Note>{s.reserved(data.reserved)}</Note><Note>{s.used(data.used)}</Note>
    </View>
  </View>
}

export function NumberField({ label, value, change, error, disabled }: {
  label: string; value: string; change: (value: string) => void; error?: string; disabled?: boolean
}) {
  return <View style={{ gap: space.xs }}>
    <Field confirmation label={label} value={value} inputMode="numeric" autoComplete="off"
      editable={!disabled} invalid={!!error} onChangeText={change} />
    {!!error && <Notice text={error} />}
  </View>
}

export function Feedback({ task }: { task: ReturnType<typeof useInviteCommand> }) {
  if (task.error) return <Notice text={task.error} />
  return task.message ? <StatusText>{task.message}</StatusText> : null
}

export function Pages<T>({ query, children }: {
  query: ReturnType<typeof useInvitePages<T>>; children: (row: T, index: number) => ReactNode
}) {
  if (query.isPending) return <Loading text={ru.loading} />
  if (query.error) return <>
    <Notice text={inviteError(query.error)} />
    <Action secondary label={ru.tryAgain} busy={query.isFetching} onPress={() => void query.refetch()} />
  </>
  if (!query.items.length) return <Note>{s.empty}</Note>
  return <>
    {query.items.map(children)}
    {query.hasNextPage && <Action secondary label={s.more} busy={query.isFetchingNextPage}
      disabled={query.isFetching} onPress={() => void query.fetchNextPage()} />}
  </>
}

export function Filter<T extends string>({ labels, selected, change }: {
  labels: Record<T, string>; selected: T; change: (value: T) => void
}) {
  const { colors } = useTheme()
  return <View style={{ flexDirection: 'row', flexWrap: 'wrap', columnGap: space.xs }}>
    {(Object.keys(labels) as T[]).map(key => <Pressable key={key} accessibilityRole="button"
      accessibilityLabel={labels[key]} accessibilityState={{ selected: key === selected }}
      aria-pressed={key === selected} onPress={() => change(key)}
      style={({ pressed }) => ({ minHeight: target, paddingHorizontal: space.sm, justifyContent: 'center',
        borderRadius: radius.field, backgroundColor: pressed ? colors.pressed : key === selected ? colors.selected : 'transparent' })}>
      <AppText variant="callout" style={{ fontWeight: selected === key ? '600' : '400' }}>{labels[key]}</AppText>
    </Pressable>)}
  </View>
}
