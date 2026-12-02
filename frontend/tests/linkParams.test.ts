// Run with `npm test`. Query-string hints for the Teams link popup, and the
// sanitiser for Microsoft's `error` code.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  cleanLinkHints,
  hintsFromSearch,
  isGuid,
  linkPopupQuery,
  sanitizeErrorCode,
} from '../src/teams/linkParams.ts'

const TID = '72f988bf-86f1-41af-91ab-2d7cd011db47'
const OID = '0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d'

test('isGuid', () => {
  assert.equal(isGuid(TID), true)
  assert.equal(isGuid(TID.toUpperCase()), true)
  for (const bad of ['', 'abc', TID + 'x', ' ' + TID, '../etc/passwd', 12, null, undefined]) {
    assert.equal(isGuid(bad), false, String(bad))
  }
})

test('the tenant/object pair is kept only when both are GUIDs', () => {
  assert.deepEqual(cleanLinkHints({ loginHint: 'a@b.c', tenantId: TID, objectId: OID }), {
    loginHint: 'a@b.c',
    tenantId: TID,
    objectId: OID,
  })
  assert.deepEqual(cleanLinkHints({ tenantId: TID }), {})
  assert.deepEqual(cleanLinkHints({ tenantId: TID, objectId: 'nope' }), {})
  assert.deepEqual(cleanLinkHints({ loginHint: 'a@b.c', objectId: OID }), { loginHint: 'a@b.c' })
})

test('popup query string round-trips and is empty without hints', () => {
  assert.equal(linkPopupQuery({}), '')
  const q = linkPopupQuery({ loginHint: 'a+b@c.d', tenantId: TID, objectId: OID })
  assert.equal(q, `?login_hint=a%2Bb%40c.d&tid=${TID}&oid=${OID}`)
  assert.deepEqual(hintsFromSearch(q), { loginHint: 'a+b@c.d', tenantId: TID, objectId: OID })
})

test('hints from a tampered query string drop the bad pair', () => {
  assert.deepEqual(hintsFromSearch(`?tid=${TID}&oid=<script>`), {})
  assert.deepEqual(hintsFromSearch('?foo=1'), {})
})

test('sanitizeErrorCode keeps letters, digits, underscores, max 64', () => {
  assert.equal(sanitizeErrorCode('access_denied'), 'access_denied')
  assert.equal(sanitizeErrorCode('<b>x</b> y&z=1'), 'bxbyz1')
  assert.equal(sanitizeErrorCode('é-—!'), '')
  assert.equal(sanitizeErrorCode('a'.repeat(100)).length, 64)
})
