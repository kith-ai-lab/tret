// Run with `npm test`. Which Teams `subPageId` values may steer the SPA.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { safeSubPagePath } from '../src/teams/subPage.ts'

test('the allowed in-app paths are accepted', () => {
  for (const ok of ['/approvals', '/approvals?finding=abc', '/approvals/x', '/batches/7', '/runs/9', '/?session=1']) {
    assert.equal(safeSubPagePath(ok), ok)
  }
})

test('other in-app paths are refused', () => {
  for (const no of ['/', '/settings', '/approvalsx', '/batches', '/batch/1', '/?x=1', '/a?session=1']) {
    assert.equal(safeSubPagePath(no), null, no)
  }
})

test('anything that could leave the app is refused', () => {
  const bad = [
    '', 'approvals', '//evil.example', '/\\evil.example', 'https://evil.example',
    '/approvals?u=https://evil.example', '/batches/../invite/T', '/runs/%2e%2e/x', '/runs/%2E%2E/x', '/batches/./x', '/approvals\nx', 12, null, undefined, {},
    '/approvals' + 'a'.repeat(512),
  ]
  for (const value of bad) assert.equal(safeSubPagePath(value), null, String(value))
})

test('the length limit is inclusive at 512', () => {
  assert.equal(safeSubPagePath('/approvals?' + 'a'.repeat(501)) !== null, true)
  assert.equal(safeSubPagePath('/approvals?' + 'a'.repeat(502)), null)
})
