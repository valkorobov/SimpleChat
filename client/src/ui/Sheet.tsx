import { createContext, useContext, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { Keyboard, ScrollView, StyleSheet, View, useWindowDimensions } from 'react-native'
import { ScreenStack, ScreenStackItem } from 'react-native-screens'
import { Action, AnnouncementsActive, AppText } from './controls'
import { FormScroll } from './FormScroll'
import { space } from './metrics'
import type { SheetSize } from './platformTypes'
import { ru } from './strings'
import { useProminentTint, useTheme } from './theme'

type Page = { key: string; title: string; content: ReactNode }
type Detail = Page & { back: () => void }
const DetailContext = createContext<((detail?: Detail) => void) | null>(null)

// Keep the editor's state with its owner (including pending challenges), out
// of navigation params. Present it in the same native stack as the list.
export function SheetDetail({ title, back, children }: { title: string; back: () => void; children: ReactNode }) {
  const present = useContext(DetailContext)
  useLayoutEffect(() => {
    present?.({ key: 'detail', title, back, content: children })
  }, [present, title, back, children])
  useLayoutEffect(() => () => present?.(), [present])
  return present ? null : children
}

type Form = { dirty: boolean; label?: string; submit?: () => void; disabled: boolean }
const FormContext = createContext<((form?: Form) => void) | null>(null)

// Keep the native button up to date without passing a closure through navigation
// params or moving the field into a different screen on every keystroke.
export function useSheetForm(form?: Form) {
  const { dirty, label, disabled, submit } = form ?? {}
  const update = useContext(FormContext)
  const save = useRef(submit)
  useLayoutEffect(() => { save.current = submit })
  const active = !!form
  useLayoutEffect(() => {
    if (!active) return
    update?.({ dirty: !!dirty, label, disabled: !!disabled, submit: () => save.current?.() })
    return () => update?.()
  }, [update, active, dirty, label, disabled])
  return !!update
}

export function PhoneSheet({ pages: source, size, hidden, back: pop, close, visible = true, onDismiss }: {
  pages: Page[]
  size: SheetSize
  hidden: boolean
  back: () => void
  close: () => void
  visible?: boolean
  onDismiss?: () => void
}) {
  const { colors, scheme, reduceMotion } = useTheme()
  const prominentTint = useProminentTint()
  const { fontScale, height } = useWindowDimensions()
  const [detail, setDetail] = useState<Detail>()
  const [sheetHeight, setSheetHeight] = useState<number>()
  const pages = detail ? [...source, detail] : source
  const back = detail?.back ?? pop
  const [form, setForm] = useState<Form>()
  const [pending, setPending] = useState<'back' | 'close'>()
  const currentPage = pages.at(-1)?.key
  useLayoutEffect(() => setPending(undefined), [currentPage])
  const compact = size === 'compact'
  const large = size === 'large' || fontScale > 1.15 || height < 540
  const detents = large ? [1] : [compact ? 264 / height : 0.5, 1]
  const exit = (way: 'back' | 'close') => {
    if (form?.dirty) {
      Keyboard.dismiss()
      setPending(way)
    } else (way === 'back' ? back : close)()
  }
  // Use one native presentation host. Nesting a native stack in a React Native
  // Modal installs two competing touch handlers for the same press on iOS.
  return <ScreenStack style={StyleSheet.absoluteFill} pointerEvents="box-none"
    onFinishTransitioning={() => { if (!visible) onDismiss?.() }}>
    <ScreenStackItem screenId="base" activityState={2} style={StyleSheet.absoluteFill}
      pointerEvents="none" headerConfig={{ hidden: true }} />
    {visible && <ScreenStackItem screenId="sheet" activityState={2} style={StyleSheet.absoluteFill}
      stackPresentation="formSheet" headerConfig={{ hidden: true }}
      stackAnimation={reduceMotion ? 'none' : 'default'} sheetGrabberVisible
      sheetAllowedDetents={detents} sheetInitialDetentIndex={0}
      preventNativeDismiss={!!form?.dirty} onNativeDismissCancelled={() => exit('close')}
      onDismissed={() => { close(); onDismiss?.() }}
      contentStyle={{ flex: 1, backgroundColor: colors.canvas }}>
      <View style={{ flex: 1 }} accessibilityViewIsModal onLayout={event => setSheetHeight(event.nativeEvent.layout.height)}
        accessibilityElementsHidden={hidden} onAccessibilityEscape={() => exit('back')}>
        <ScreenStack style={{ flex: 1 }}>
          {pages.map(({ key, title, content }, index) => {
            const top = index === pages.length - 1
            return <ScreenStackItem key={key} screenId={key} style={StyleSheet.absoluteFill}
              activityState={2} stackPresentation="push" stackAnimation={reduceMotion ? 'none' : 'default'}
              preventNativeDismiss={top && form?.dirty} onNativeDismissCancelled={() => exit('back')}
              onDismissed={index && top ? back : undefined}
              contentStyle={{ flex: 1, backgroundColor: colors.canvas }}
              headerConfig={{
                title, titleColor: colors.text, color: colors.text, hideShadow: true,
                experimental_userInterfaceStyle: scheme, backButtonDisplayMode: 'minimal',
                headerLeftBarButtonItems: index ? undefined : [{
                  type: 'button', icon: { type: 'sfSymbol', name: 'xmark' }, accessibilityLabel: ru.close,
                  onPress: () => exit('close'),
                }],
                headerRightBarButtonItems: top && form?.label && form.submit ? [{
                  type: 'button', icon: { type: 'sfSymbol', name: 'checkmark' }, accessibilityLabel: form.label,
                  variant: 'prominent', tintColor: prominentTint, disabled: form.disabled || !!pending,
                  onPress: form.submit,
                }] : undefined,
              }}>
              <FormContext.Provider value={top ? setForm : null}>
                <DetailContext.Provider value={index === source.length - 1 ? setDetail : null}>
                  <FormScroll key={key === 'detail' ? title : key} sheetHeight={sheetHeight}
                    keyboardDismissMode={compact ? 'none' : 'interactive'} style={{ flex: 1 }}
                    contentContainerStyle={{ padding: space.lg, paddingBottom: space.xxl * 2 }}>
                    <AnnouncementsActive.Provider value={top && !hidden && !pending}>{content}</AnnouncementsActive.Provider>
                  </FormScroll>
                </DetailContext.Provider>
              </FormContext.Provider>
              {top && pending && <View accessibilityViewIsModal style={[StyleSheet.absoluteFill, {
                backgroundColor: colors.canvas, padding: space.xl,
              }]}>
                <ScrollView contentContainerStyle={{ gap: space.lg }} keyboardShouldPersistTaps="handled">
                  <AppText accessibilityRole="header" variant="title">{ru.unsaved}</AppText>
                  <Action label={ru.keepEditing} onPress={() => setPending(undefined)} />
                  <Action label={ru.discard} danger onPress={() => {
                    setPending(undefined)
                    if (pending === 'back') back()
                    else close()
                  }} />
                </ScrollView>
              </View>}
            </ScreenStackItem>
          })}
        </ScreenStack>
      </View>
      {hidden && <View accessibilityViewIsModal style={[StyleSheet.absoluteFill, { backgroundColor: colors.canvas }]} />}
    </ScreenStackItem>}
  </ScreenStack>
}
