import { Children, Fragment, isValidElement, type ReactNode } from 'react'
import { View } from 'react-native'
import { AppText, Separator } from '../../ui/controls'
import { space } from '../../ui/metrics'
import { Section } from '../groups/controls'

export function SettingsGroup({ title, note, children }: {
  title?: string; note?: string; children: ReactNode
}) {
  const rows = Children.toArray(children)
  return <View style={{ gap: space.sm }}>
    {title && <AppText accessibilityRole="header" variant="headline" style={{ paddingHorizontal: space.lg }}>
      {title}
    </AppText>}
    {rows.length > 0 && <Section>
      {rows.map((entry, index) => <Fragment key={isValidElement(entry) ? entry.key : index}>
        {index > 0 && <View style={{ marginLeft: 44 }}><Separator /></View>}
        {entry}
      </Fragment>)}
    </Section>}
    {note && <AppText variant="callout" tone="secondary" style={{ paddingHorizontal: space.lg }}>{note}</AppText>}
  </View>
}
