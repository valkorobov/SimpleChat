// Textareas have no DOM range for the caret. On reflow, measure its visual
// line with the same width and wrapping, without changing focus or selection.
export function revealCaret(input: HTMLTextAreaElement) {
  if (input !== document.activeElement || input.scrollHeight <= input.clientHeight) return
  const caret = input.selectionDirection === 'backward' ? input.selectionStart : input.selectionEnd
  if (caret === input.value.length || caret === 0) {
    input.scrollTop = caret ? input.scrollHeight : 0
    return
  }

  const style = getComputedStyle(input)
  const mirror = document.createElement('div')
  Object.assign(mirror.style, {
    position: 'fixed', visibility: 'hidden', top: 0, left: 0,
    width: input.clientWidth + 'px', boxSizing: 'border-box', padding: style.padding,
    font: style.font, lineHeight: style.lineHeight, letterSpacing: style.letterSpacing,
    whiteSpace: style.whiteSpace, wordBreak: style.wordBreak, overflowWrap: style.overflowWrap,
  })
  // Keep the rest of the word so it wraps on the same line as the caret.
  const tail = document.createElement('span')
  tail.textContent = input.value.slice(caret)
  mirror.append(input.value.slice(0, caret), tail)
  document.body.append(mirror)
  const top = tail.offsetTop
  mirror.remove()
  const bottom = top + parseFloat(style.lineHeight)
  if (top < input.scrollTop) input.scrollTop = top
  else if (bottom > input.scrollTop + input.clientHeight) input.scrollTop = bottom - input.clientHeight
}
