import assert from 'node:assert/strict'
import { test } from 'node:test'
import { dark, darkHighContrast, light, lightHighContrast, paletteFor, type Palette } from '../src/ui/colors.ts'

function luminance(hex: string) {
  assert.match(hex, /^#[0-9a-f]{6}$/i)
  const [r, g, b] = [1, 3, 5].map(offset => {
    const s = parseInt(hex.slice(offset, offset + 2), 16) / 255
    return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4
  })
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

for (const scheme of ['light', 'dark'] as const) {
  for (const highContrast of [false, true]) {
    const palette = paletteFor(scheme, highContrast)
    const minimumText = highContrast ? 7 : 4.5
    test(`ADR-008 contrast in the ${scheme} palette with Increase Contrast ${highContrast ? 'on' : 'off'}`, () => {
      const expected = highContrast ? { light: lightHighContrast, dark: darkHighContrast } : { light, dark }
      assert.equal(palette, expected[scheme])
      function check(foreground: keyof Palette, background: keyof Palette, minimum: number) {
        const a = luminance(palette[foreground])
        const b = luminance(palette[background])
        const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05)
        assert.ok(ratio >= minimum, `${foreground} on ${background}: ${ratio} < ${minimum}`)
      }

      for (const bg of ['canvas', 'surface', 'sent', 'reaction', 'pressed', 'selected', 'disabled'] as const) {
        for (const fg of ['text', 'secondary', 'placeholder', 'accent', 'danger'] as const) {
          check(fg, bg, minimumText)
        }
        check('focus', bg, 3)
        check('outline', bg, 3)
        if (highContrast) check('divider', bg, 3)
      }
      check('onAccent', 'accent', minimumText)
      check('onDanger', 'danger', minimumText)
      check('onDisabled', 'disabled', minimumText)
    })
  }
}
