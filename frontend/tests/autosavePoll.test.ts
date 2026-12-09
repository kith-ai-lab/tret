// Run with `npm test` (node's built-in runner).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  AUTOSAVE_POLL_LIMIT_MS,
  FINAL_CHECK_AT_MS,
  findSavedFile,
  hasPendingSave,
  isPendingSaveStatus,
  nextAutosaveCheck,
  settledSaveNote,
} from '../src/components/chat/autosavePoll.ts'

test('the first two checks happen at 4 s and 12 s even with nothing pending', () => {
  assert.equal(nextAutosaveCheck({ step: 0, elapsedMs: 0, hasPending: false }), 4000)
  assert.equal(nextAutosaveCheck({ step: 1, elapsedMs: 4000, hasPending: false }), 8000)
})

test('after that it checks every 10 s only while something is pending', () => {
  assert.equal(nextAutosaveCheck({ step: 2, elapsedMs: 12000, hasPending: true }), 10_000)
  assert.equal(nextAutosaveCheck({ step: 5, elapsedMs: 42000, hasPending: true }), 10_000)
  assert.equal(nextAutosaveCheck({ step: 2, elapsedMs: 12000, hasPending: false }), null)
})

test('it stops for good after two minutes, bar one final check at 125 s', () => {
  assert.equal(nextAutosaveCheck({ step: 11, elapsedMs: 110_000, hasPending: true }), 10_000)
  // the regular checks end at 112 s; the last one is still pending: look once more at 125 s
  assert.equal(nextAutosaveCheck({ step: 12, elapsedMs: 112_000, hasPending: true }), FINAL_CHECK_AT_MS - 112_000)
  assert.equal(nextAutosaveCheck({ step: 12, elapsedMs: 120_000, hasPending: true }), 5000)
  // nothing pending at the last check: nothing more
  assert.equal(nextAutosaveCheck({ step: 12, elapsedMs: 112_000, hasPending: false }), null)
  // after the final check the chain ends
  assert.equal(nextAutosaveCheck({ step: 13, elapsedMs: FINAL_CHECK_AT_MS, hasPending: true }), null)
  assert.ok(FINAL_CHECK_AT_MS > AUTOSAVE_POLL_LIMIT_MS)
})

test('a chain restarted at step 2 (a save answered "still saving") polls every 10 s', () => {
  assert.equal(nextAutosaveCheck({ step: 2, elapsedMs: 0, hasPending: true }), 10_000)
})

test('only saves without a final status are pending', () => {
  assert.equal(isPendingSaveStatus('pending_approval'), true)
  assert.equal(isPendingSaveStatus('uploaded'), false)
  assert.equal(isPendingSaveStatus('failed'), false)
  assert.equal(isPendingSaveStatus('rejected'), false)
})

test('hasPendingSave looks through every message of the conversation', () => {
  assert.equal(hasPendingSave(null), false)
  assert.equal(hasPendingSave({ messages: [{ saved_files: [{ status: 'uploaded', chat_save: true }] }, {}] }), false)
  assert.equal(
    hasPendingSave({
      messages: [
        { saved_files: [{ status: 'uploaded', chat_save: true }] },
        { saved_files: [{ status: 'pending_approval', chat_save: true }] },
      ],
    }),
    true,
  )
})

test('an agent proposal waiting for approval is not a pending save', () => {
  assert.equal(hasPendingSave({ messages: [{ saved_files: [{ status: 'pending_approval', chat_save: false }] }] }), false)
  assert.equal(hasPendingSave({ messages: [{ saved_files: [{ status: 'pending_approval' }] }] }), false)
})

test('a save answered "unchanged" for another block is found by its finding id', () => {
  const conversation = {
    messages: [
      { saved_files: [{ finding_id: 'a', status: 'uploaded', filename: 'one.md' }] },
      { saved_files: [{ finding_id: 'b', status: 'pending_approval', filename: 'two.md' }] },
    ],
  }
  assert.equal(findSavedFile(conversation, 'b')?.filename, 'two.md')
  assert.equal(findSavedFile(conversation, 'zzz'), null)
  assert.equal(findSavedFile(conversation, undefined), null)
})

test('the "still saving" note settles when the awaited save reaches a final status', () => {
  assert.equal(settledSaveNote(null), null)
  assert.equal(settledSaveNote({ status: 'pending_approval', filename: 'two.md' }), null)
  assert.deepEqual(settledSaveNote({ status: 'uploaded', filename: 'two.md' }), { kind: 'ok', text: 'Saved two.md' })
  assert.deepEqual(settledSaveNote({ status: 'failed', filename: 'two.md' }), { kind: 'err', text: 'Could not save the file' })
})
