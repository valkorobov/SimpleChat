import assert from 'node:assert/strict';
import { test } from 'node:test';
import { dark, light, type Palette } from '../src/ui/colors.ts';

function luminance(hex: string) {
  assert.match(hex, /^#[0-9a-f]{6}$/i);
  const [r, g, b] = [1, 3, 5].map(offset => {
    const s = parseInt(hex.slice(offset, offset + 2), 16) / 255;
    return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

for (const [mode, palette] of Object.entries({ light, dark })) {
  test(`ADR-008 contrast in the ${mode} palette`, () => {
    function check(foreground: keyof Palette, background: keyof Palette, minimum: number) {
      const a = luminance(palette[foreground]);
      const b = luminance(palette[background]);
      const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
      assert.ok(ratio >= minimum, `${foreground} on ${background}: ${ratio} < ${minimum}`);
    }

    for (const bg of ['canvas', 'surface', 'sent', 'reaction'] as const) {
      for (const fg of ['text', 'secondary', 'accent', 'danger'] as const) check(fg, bg, 4.5);
      check('focus', bg, 3);
      check('outline', bg, 3);
    }
    check('onAccent', 'accent', 4.5);
  });
}
