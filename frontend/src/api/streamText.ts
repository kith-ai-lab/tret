// Joins streamed text across steps. Pure, so node --test can run it.

/** Appends one `text_delta`. The engine streams each step's text on its own, and a
 *  tool call ends a step, so text on either side of one would run together
 *  ("folder.Let me look"). When a step break is pending and there is text that
 *  does not already end in whitespace, a blank line goes in first. A delta in the
 *  middle of a step (no break pending) is appended untouched. */
export function appendTextDelta(
  text: string,
  delta: string,
  stepBreak: boolean,
): { text: string; stepBreak: boolean } {
  if (delta === '') return { text, stepBreak }
  let gap = ''
  if (stepBreak && text !== '') {
    // A paragraph break unless there is one already; a single newline (a list item,
    // a line) gets one more, and other trailing whitespace is left as it is.
    if (/\n\n$/.test(text)) gap = ''
    else if (/\n$/.test(text)) gap = '\n'
    else if (!/\s$/.test(text)) gap = '\n\n'
  }
  return { text: text + gap + delta, stepBreak: false }
}
