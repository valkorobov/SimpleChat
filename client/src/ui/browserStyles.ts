import { dark, darkHighContrast, type Palette } from './colors.ts'

export const panelOpacityPercent = 94

// Keep interaction styles in CSS so changing pointer, motion or transparency
// preferences doesn't remount a single input or add a listener to every row.
export function browserStyles(c: Palette) {
  return `
    :root {
      background-color: ${c.canvas};
      accent-color: ${c.accent};
      scrollbar-color: ${c.outline} transparent;
      --sc-focus: ${c.focus};
      --sc-pressed: ${c.pressed};
    }
    [data-sc="viewer"] { --sc-focus: ${dark.focus}; --sc-pressed: ${dark.pressed} }
    html[data-high-contrast="true"] [data-sc="viewer"] {
      --sc-focus: ${darkHighContrast.focus};
      --sc-pressed: ${darkHighContrast.pressed};
    }
    :where(a[href],button,summary,select,label[for],label:has(input:is([type="checkbox"],[type="radio"])),
      input[type="checkbox"],input[type="radio"],[role="button"],[role="radio"],[role="checkbox"],
      [role="tab"],[role="switch"]) { cursor: pointer }
    :disabled, [aria-disabled="true"] { cursor: not-allowed }
    /* Pressable disables pointer hit testing on its padding. Keep the whole disabled target under one cursor. */
    [role="button"][aria-disabled="true"] { pointer-events: auto !important }
    @media (forced-colors: none) {
      ::selection { background: ${c.accent}; color: ${c.onAccent} }
      [data-sc="viewer"] ::selection { background: ${dark.accent}; color: ${dark.onAccent} }
      html[data-high-contrast="true"] [data-sc="viewer"] ::selection {
        background: ${darkHighContrast.accent}; color: ${darkHighContrast.onAccent};
      }
    }
    input, textarea { caret-color: ${c.accent} }
    /* Field and the composer draw a single focus ring around the entire control. */
    [data-sc="field"] :is(input,textarea):focus, #message-input:focus { outline: none !important }
    a { text-underline-offset: .15em }
    :where(:not(input):not(textarea), input[type="checkbox"]):focus-visible {
      outline: 2px solid var(--sc-focus) !important;
      outline-offset: 2px;
      scroll-margin-block: 6px;
    }
    html[data-high-contrast="true"] :where(:not(input):not(textarea), input[type="checkbox"]):focus-visible { outline-width: 3px !important }
    [data-sc="viewer"] [role="region"]:focus-visible { outline-offset: -4px }
    /* A sole suggestion fills its scrollport, including in the message editor. */
    [data-sc="mention"]:focus-visible { outline-offset: -4px }
    html[data-reduce-motion="true"] * { scroll-behavior: auto !important }
    .sc-skip {
      position: absolute;
      z-index: 1;
      top: 8px;
      left: 8px;
      /* The call bar can occupy the space above the chat. Keep unfocused
         keyboard shortcuts clipped in place, outside the pointer hit area. */
      clip-path: inset(50%);
      pointer-events: none;
      background: ${c.surface};
      color: ${c.accent};
      font: 600 16px/22px system-ui, sans-serif;
      padding: 12px 16px;
      border: 0;
      border-radius: 12px;
    }
    .sc-skip:focus { clip-path: none; pointer-events: auto }
    .sc-dialog {
      position: fixed;
      inset: auto;
      margin: 0;
      padding: 0;
      border: 0;
      width: 460px;
      background: transparent;
      color: ${c.text};
      border-radius: 20px;
      overflow: hidden;
      box-shadow: 0 0 0 1px ${c.divider}, 0 16px 52px rgba(0, 0, 0, .22);
    }
    .sc-dialog[open] { display: flex; flex-direction: column }
    .sc-dialog::backdrop { background: ${c.backdrop} }
    .sc-dialog[data-popup="true"] { width: 324px; box-shadow: 0 0 0 1px ${c.divider}, 0 8px 36px rgba(0, 0, 0, .22) }
    .sc-dialog[data-popup="true"]::backdrop { background: transparent }
    .sc-dialog:has([data-sc="reactions"]) { width: 410px }
    .sc-dialog:has([data-sc="room-stage"]) { width: 940px }
    .sc-dialog > div { min-height: 0; max-height: inherit }
    .sc-dialog [data-sc="dialog-header"] { flex-shrink: 0 }
    .sc-dialog [data-sc="reactions"] { justify-content: center }
    .sc-dialog [data-sc="reactions"] > [role="button"] { border-radius: 50% }
    @media (max-width: 423px) {
      .sc-dialog [data-sc="reactions"] { max-width: 210px; align-self: center }
    }
    @media (prefers-reduced-motion: no-preference) {
      .sc-dialog[open]:not([data-popup="true"]) { animation: sc-appear 155ms cubic-bezier(.16, 1, .3, 1) }
      @keyframes sc-appear { from { opacity: .8; transform: translateY(6px) } }
    }
    @media (hover: hover) and (pointer: fine) {
      [data-sc="primary"]:not([aria-disabled="true"]):hover:not(:active) {
        box-shadow: inset 0 0 0 3px color-mix(in srgb, ${c.onAccent} 34%, transparent);
      }
      [data-sc="icon"]:not([aria-disabled="true"]):hover:not(:active),
      [data-sc="mention"]:hover:not(:active),
      [data-sc="row"]:not([aria-disabled="true"]):hover:not(:active),
      :is(nav,[role="navigation"]) [role="button"][id^="chat-"]:not([aria-current]):hover,
      #thread-title[role="button"]:hover { background-color: var(--sc-pressed) !important }
      [data-sc="message"]:not(:hover):not(:focus-within) > [data-sc="icon"] { opacity: 0 }
      [data-sc="reactions"] > [role="button"]:not([aria-disabled="true"]):hover:not(:active) {
        background-color: ${c.selected} !important;
      }
    }
    @supports ((backdrop-filter: blur(1px)) or (-webkit-backdrop-filter: blur(1px))) and (color: color-mix(in srgb, white, black)) {
      @media (prefers-reduced-transparency: no-preference) and (prefers-contrast: no-preference) and (forced-colors: none) {
        html[data-high-contrast="false"] .sc-dialog[data-popup="true"] > div,
        html[data-high-contrast="false"] #message-bar {
          background-color: color-mix(in srgb, ${c.surface} ${panelOpacityPercent}%, transparent) !important;
          -webkit-backdrop-filter: blur(16px);
          backdrop-filter: blur(16px);
        }
      }
    }
    @media (forced-colors: active) {
      [data-sc="upload"] { forced-color-adjust: none; background-color: Canvas !important; border-color: CanvasText !important }
      [data-sc="upload"] > div { background-color: CanvasText !important }
      .sc-dialog, #message-bar { border: 1px solid CanvasText }
      [aria-current="page"], [aria-checked="true"] { outline: 2px solid Highlight; outline-offset: -2px }
    }
  `
}
