import { ArrowDown } from 'lucide-react-native'
import type { ReactElement, RefObject } from 'react'
import { FlatList, Platform, Pressable, StyleSheet, View, type ListRenderItem, type ViewInstance } from 'react-native'
import { isIOS } from '../../platform/apple'
import { AppText } from '../../ui/controls'
import { layout, space, target } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { useTheme } from '../../ui/theme'
import { strings } from './strings'
import { rowKey, type Row } from './timeline'
import type { useFeedPosition } from './useFeedPosition'

// Both feeds measure anchors against the same viewport, excluding the footer.
export function Feed({ rows, position, viewport, earlier, renderItem, jump, arrivals = 0, testID }: {
  rows: Row[]
  position: ReturnType<typeof useFeedPosition>
  viewport: RefObject<ViewInstance | null>
  earlier?: ReactElement
  renderItem: ListRenderItem<Row>
  jump?: RefObject<ViewInstance | null>
  arrivals?: number
  testID?: string
}) {
  const { colors } = useTheme()
  const { list, away, align, latest, beginDrag, onScroll } = position
  return <>
    <View style={styles.root} ref={viewport} collapsable={false} testID="message-history">
      <FlatList
        testID={testID}
        ref={list}
        data={rows}
        keyExtractor={rowKey}
        initialNumToRender={52}
        maxToRenderPerBatch={50}
        keyboardShouldPersistTaps="handled"
        keyboardDismissMode="interactive"
        contentContainerStyle={styles.feed}
        scrollEventThrottle={16}
        onScrollBeginDrag={beginDrag}
        onScroll={onScroll}
        onScrollToIndexFailed={({ index, averageItemLength }) =>
          list.current?.scrollToOffset({ offset: index * averageItemLength, animated: false })}
        onLayout={align}
        onContentSizeChange={align}
        maintainVisibleContentPosition={Platform.OS === 'web' ? undefined : { minIndexForVisible: 1 }}
        ListHeaderComponent={earlier}
        renderItem={renderItem}
      />
    </View>
    {away && (
      <Pressable
        ref={jump}
        onPress={latest}
        accessibilityRole="button"
        accessibilityLabel={arrivals ? `${strings.jump}, ${arrivals}` : strings.bottom}
        style={({ pressed }) => [styles.jump, { backgroundColor: pressed ? colors.pressed : colors.surface,
          borderColor: colors.outline }]}
      >
        <SymbolIcon icon={ArrowDown} symbol="arrow.down" bold color={colors.accent} size={20} />
        {arrivals > 0 && <AppText variant="caption" tone="accent" style={styles.count}>{arrivals}</AppText>}
      </Pressable>
    )}
  </>
}

const styles = StyleSheet.create({
  root: { flex: 1, minHeight: 0, minWidth: 0 },
  feed: { paddingVertical: space.md, paddingHorizontal: isIOS ? space.md : space.lg },
  jump: {
    ...layout.row, position: 'absolute', right: space.lg, bottom: space.sm, gap: space.xs,
    justifyContent: 'center', minWidth: target, minHeight: target, paddingHorizontal: 10,
    borderRadius: target / 2, borderWidth: StyleSheet.hairlineWidth,
  },
  count: { fontWeight: '600', fontVariant: ['tabular-nums'] },
})
