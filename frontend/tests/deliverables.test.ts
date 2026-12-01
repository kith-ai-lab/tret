// Run with `npm test`. Mirrors backend tests/test_chat_save_round2.py: the fence
// index and the continuation join must agree with api/chat_preview.py.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  firstHeadingSlug,
  joinedContent,
  saveableBlocks,
  scanFences,
  threadItems,
} from '../src/components/chat/deliverables.ts'

const REPLY = [
  '# Week 3 summary',
  '',
  '```md',
  '# Notes',
  '- a',
  '```',
  '',
  '```python',
  'print(1)',
  '```',
  '',
  '```csv',
  'site,kwh',
  'A,100',
  '```',
  '',
  '```html',
  '<title>Deck One</title><p>x</p>',
  '```',
  '',
  '```csv',
  'a,b',
  '```',
].join('\n')

test('fences are indexed across all languages, like the backend', () => {
  assert.deepEqual(
    scanFences(REPLY).map((f) => [f.index, f.lang]),
    [[0, 'md'], [1, 'python'], [2, 'csv'], [3, 'html'], [4, 'csv']],
  )
  assert.equal(scanFences('<!doctype html><html></html>')[0].lang, 'html')
  assert.equal(scanFences('```csv\na,b').length, 1) // unclosed fence runs to the end
})

test('saveable blocks: names from headings/titles, unique, python skipped', () => {
  const blocks = saveableBlocks(REPLY)
  assert.deepEqual(
    blocks.map((b) => [b.fence, b.filename]),
    [[0, 'notes.md'], [2, 'week-3-summary.csv'], [3, 'deck-one.html'], [4, 'week-3-summary-2.csv']],
  )
  assert.equal(saveableBlocks('```json\n{}\n```')[0].filename, 'deliverable.json')
  assert.equal(firstHeadingSlug('```md\n# in fence\n```\n## Real one'), 'real-one')
})

test('continuations join into one reply addressed by the first message', () => {
  const msgs = [
    { role: 'user', content: 'make it', run_id: null, ts: '' },
    { role: 'assistant', content: '```csv\na,b\n1,', run_id: 'r1', ts: '', truncated: true },
    { role: 'user', content: 'Continue', run_id: null, ts: '', continuation: true },
    { role: 'assistant', content: '2\n```', run_id: 'r2', ts: '', continuation: true },
    { role: 'user', content: 'thanks', run_id: null, ts: '' },
    { role: 'assistant', content: 'ok', run_id: 'r3', ts: '' },
  ] as Parameters<typeof threadItems>[0]
  const items = threadItems(msgs)
  assert.deepEqual(items.map((i) => [i.kind, i.index]), [['user', 0], ['assistant', 1], ['user', 4], ['assistant', 5]])
  const turn = items[1]
  assert.ok(turn.kind === 'assistant')
  assert.equal(turn.parts.length, 2)
  assert.equal(joinedContent(turn.parts), '```csv\na,b\n1,2\n```')
  assert.equal(saveableBlocks(joinedContent(turn.parts))[0].text, 'a,b\n1,2')
})
