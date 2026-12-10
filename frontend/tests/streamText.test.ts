// Run with `npm test` (node's built-in runner).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { appendTextDelta } from '../src/api/streamText.ts'

test('text after a tool call starts a new paragraph', () => {
  const r = appendTextDelta('I saved it to the folder.', 'Let me look', true)
  assert.equal(r.text, 'I saved it to the folder.\n\nLet me look')
  assert.equal(r.stepBreak, false)
})

test('deltas in the middle of a step are appended untouched', () => {
  const a = appendTextDelta('', 'Let me', false)
  const b = appendTextDelta(a.text, ' look', a.stepBreak)
  assert.equal(b.text, 'Let me look')
})

test('no separator when the text already ends in whitespace or is empty', () => {
  assert.equal(appendTextDelta('Done.\n\n', 'Next', true).text, 'Done.\n\nNext')
  assert.equal(appendTextDelta('Done. ', 'Next', true).text, 'Done. Next')
  assert.equal(appendTextDelta('', 'First', true).text, 'First')
})

test('an empty delta keeps the pending break for the next real text', () => {
  const a = appendTextDelta('One.', '', true)
  assert.equal(a.stepBreak, true)
  assert.equal(appendTextDelta(a.text, 'Two.', a.stepBreak).text, 'One.\n\nTwo.')
})

test('a single trailing newline gets one more, so the next step does not join a list item', () => {
  assert.equal(appendTextDelta('- first item\n', 'Now the totals', true).text, '- first item\n\nNow the totals')
})
