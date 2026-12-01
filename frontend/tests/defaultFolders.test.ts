// Run with `npm test`. Mirrors backend tests/test_cohort_round2_api.py's
// inheritance rules (api/chat.py `_user_recent_folders`).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { defaultSessionFolders } from '../src/components/chat/defaultFolders.ts'
import type { ConversationSummary, SessionFolder } from '../src/api/client.ts'

const A: SessionFolder = { drive_id: 'd', item_id: 'a', name: 'A', path: 'A', web_url: null }
const B: SessionFolder = { drive_id: 'd', item_id: 'b', name: 'B', path: 'B', web_url: null }
const conv = (id: string, over: Partial<ConversationSummary>): ConversationSummary => ({
  id,
  title: null,
  harness_id: 'h',
  message_count: 0,
  updated_at: null,
  created_by: 'me',
  folders: [],
  ...over,
})

test('takes the newest of my sessions that has folders', () => {
  const list = [conv('1', {}), conv('2', { folders: [B] }), conv('3', { folders: [A] })]
  assert.deepEqual(defaultSessionFolders(list, 'me'), [B])
})

test('skips archived sessions and other users', () => {
  const list = [
    conv('1', { folders: [A], archived_at: '2026-01-01' }),
    conv('2', { folders: [B], created_by: 'someone-else' }),
  ]
  assert.deepEqual(defaultSessionFolders(list, 'me'), [])
})

test('nothing without a known user or creator', () => {
  assert.deepEqual(defaultSessionFolders([conv('1', { folders: [A] })], null), [])
  assert.deepEqual(defaultSessionFolders([conv('1', { folders: [A], created_by: undefined })], 'me'), [])
})
