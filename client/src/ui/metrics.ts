import { Platform, StyleSheet } from 'react-native'

export const space = { xs: 4, sm: 8, md: 12, lg: 16, xl: 20, xxl: 24 } as const
export const radius = { field: 12, button: 14, panel: 20, round: 22, floating: 27 } as const
export const target = 44
const bodySize = Platform.OS === 'ios' ? 17 : 16

export const typography = StyleSheet.create({
  title: { fontSize: 20, lineHeight: 26, fontWeight: '600' },
  headline: { fontSize: bodySize, lineHeight: 22, fontWeight: '600' },
  body: { fontSize: bodySize, lineHeight: 22 },
  callout: { fontSize: 15, lineHeight: 21 },
  caption: { fontSize: 13, lineHeight: 18 },
})

export const textRamp = {
  title: 'title3', headline: 'headline', body: 'body', callout: 'callout', caption: 'footnote',
} as const

export const layout = StyleSheet.create({
  row: { flexDirection: 'row', alignItems: 'center', gap: space.md, minHeight: 48 },
  icon: { width: target, height: target, borderRadius: radius.round, justifyContent: 'center', alignItems: 'center' },
  menu: { flex: 1, alignItems: 'center', justifyContent: 'center', padding: space.lg },
  focus: { outlineStyle: 'solid', outlineOffset: 2, outlineWidth: 2 },
})
