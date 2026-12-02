// Run with `npm test`.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { draftKind, formatSize, groupDrafts } from '../src/components/chat/drafts.ts'

const d = (filename: string, v: number, superseded: boolean, id = `${filename}-${v}`) => ({
  document_id: id,
  filename,
  byte_size: 10,
  content_type: null,
  draft_version: v,
  superseded,
  updated_at: '2026-12-01T00:00:00Z',
})

test('groupDrafts: latest per name, earlier ones listed, across parts', () => {
  const groups = groupDrafts([
    { drafted_files: [d('a.md', 1, true), d('b.csv', 1, false)] },
    { drafted_files: [d('a.md', 2, false)] },
    {},
  ])
  assert.equal(groups.length, 2)
  assert.equal(groups[0].latest.draft_version, 2)
  assert.deepEqual(groups[0].earlier.map((x) => x.draft_version), [1])
  assert.equal(groups[1].latest.filename, 'b.csv')
  assert.equal(groups[1].earlier.length, 0)
})

test('groupDrafts: all superseded falls back to the highest version; duplicates dropped', () => {
  const groups = groupDrafts([{ drafted_files: [d('a.md', 1, true), d('a.md', 2, true), d('a.md', 2, true)] }])
  assert.equal(groups[0].latest.draft_version, 2)
  assert.equal(groups[0].earlier.length, 1)
})

test('formatSize and draftKind', () => {
  assert.equal(formatSize(300), '300 B')
  assert.equal(formatSize(12 * 1024), '12 KB')
  assert.equal(formatSize(1.5 * 1024 * 1024), '1.5 MB')
  assert.equal(draftKind('x.HTML'), 'html')
  assert.equal(draftKind('x.md'), 'markdown')
  assert.equal(draftKind('x.csv'), 'text')
})
