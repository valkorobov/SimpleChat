import assert from 'node:assert/strict'
import { test } from 'node:test'
import { panelOpacityPercent } from '../src/ui/browserStyles.ts'
import { dark, darkHighContrast, light, lightHighContrast, paletteFor, type Palette } from '../src/ui/colors.ts'

function luminance(hex: string) {
  assert.match(hex, /^#[0-9a-f]{6}$/i)
  const [r, g, b] = [1, 3, 5].map(offset => {
    const s = parseInt(hex.slice(offset, offset + 2), 16) / 255
    return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4
  })
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

function contrast(foreground: string, background: string) {
  const a = luminance(foreground)
  const b = luminance(background)
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05)
}

for (const scheme of ['light', 'dark'] as const) {
  test(`Web panels preserve contrast over images in the ${scheme} palette`, () => {
    const palette = paletteFor(scheme, false)
    const opacity = panelOpacityPercent / 100
    // Blur averages pixels. Black and white bound every channel of any
    // sRGB image. Round towards the foreground for the worst case.
    const round = scheme === 'light' ? Math.floor : Math.ceil
    for (const backdrop of [0, 255]) {
      const surface = palette.surface.replace(/[0-9a-f]{2}/gi, channel =>
        round(parseInt(channel, 16) * opacity + backdrop * (1 - opacity)).toString(16).padStart(2, '0'))
      for (const key of ['text', 'secondary', 'placeholder', 'accent', 'danger', 'outline', 'focus'] as const) {
        const minimum = key === 'outline' || key === 'focus' ? 3 : 4.5
        const ratio = contrast(palette[key], surface)
        assert.ok(ratio >= minimum, `${key} on ${surface}: ${ratio} < ${minimum}`)
      }
    }
  })

  for (const highContrast of [false, true]) {
    const palette = paletteFor(scheme, highContrast)
    const minimumText = highContrast ? 7 : 4.5
    test(`Monochrome ${scheme} canvas and blue accents with Increase Contrast ${highContrast ? 'on' : 'off'}`, () => {
      assert.equal(palette.canvas, scheme === 'dark' ? '#000000' : '#FFFFFF')
      assert.equal(palette.text, scheme === 'dark' ? '#FFFFFF' : '#000000')
      assert.equal(new Set([palette.canvas, palette.surface, palette.sent]).size, 3)
      for (const [key, color] of Object.entries(palette)) {
        if (key === 'backdrop') {
          assert.match(color, /^rgba\(0,0,0,0\.\d+\)$/)
          continue
        }
        const [red, green, blue] = [1, 3, 5].map(offset => parseInt(color.slice(offset, offset + 2), 16))
        if (key === 'accent' || key === 'focus') {
          assert.ok(red < green && green < blue, `${key} should be blue: ${color}`)
        } else {
          assert.ok(red === green && green === blue, `${key} should be neutral: ${color}`)
        }
      }
    })

    test(`ADR-008 contrast in the ${scheme} palette with Increase Contrast ${highContrast ? 'on' : 'off'}`, () => {
      const expected = highContrast ? { light: lightHighContrast, dark: darkHighContrast } : { light, dark }
      assert.equal(palette, expected[scheme])
      function check(foreground: keyof Palette, background: keyof Palette, minimum: number) {
        const ratio = contrast(palette[foreground], palette[background])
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
      // The pressed fill changes without dimming the label or the icon.
      check('onAccent', 'text', minimumText)
      check('onDanger', 'secondary', minimumText)
      check('onDisabled', 'disabled', minimumText)
    })
  }
}
