// Run with `npm test` (node's built-in runner).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { hasUnresolvedFailure, saveTargetKey } from '../src/components/chat/savedFiles.ts'

const f = (status: string, message: number | null, fence: number | null, filename = 'week3.html', document_id: string | null = null) => ({
  status,
  message,
  fence,
  filename,
  document_id,
})

test('a failed save followed by a successful retry of the same block is no problem', () => {
  assert.equal(hasUnresolvedFailure([f('failed', 0, 1), f('uploaded', 0, 1, 'week3-v1.html')]), false)
})

test('a failed save on its own is a problem', () => {
  assert.equal(hasUnresolvedFailure([f('failed', 0, 1)]), true)
})

test('a failure on block X is not cleared by a success on block Y', () => {
  assert.equal(hasUnresolvedFailure([f('failed', 0, 1), f('uploaded', 0, 2, 'other.html')]), true)
})

test('a success followed by a later failure of the same block is a problem', () => {
  assert.equal(hasUnresolvedFailure([f('uploaded', 0, 1), f('failed', 0, 1)]), true)
})

test('drafted files are keyed by document, and by name without -vN when nothing else is known', () => {
  assert.equal(hasUnresolvedFailure([f('failed', null, null, 'a.md', 'd1'), f('uploaded', null, null, 'a-v2.md', 'd1')]), false)
  assert.equal(hasUnresolvedFailure([f('failed', null, null, 'a.md', 'd1'), f('uploaded', null, null, 'a.md', 'd2')]), true)
  assert.equal(saveTargetKey(f('failed', null, null, 'Plan-v3.html')), saveTargetKey(f('uploaded', null, null, 'plan.html')))
})

test('no attempts means no problem', () => {
  assert.equal(hasUnresolvedFailure([]), false)
})

test('an agent proposal of a draft that failed is cleared by a later Save of the same draft', () => {
  // The proposal keeps the document in its source (no document_id); the server key matches them.
  const proposal = { ...f('failed', null, null, 'report.md'), save_key: 'doc:d1' }
  const save = { ...f('uploaded', null, null, 'report-v1.md', 'd1'), save_key: 'doc:d1' }
  assert.equal(hasUnresolvedFailure([proposal, save]), false)
  assert.equal(hasUnresolvedFailure([proposal]), true)
})
