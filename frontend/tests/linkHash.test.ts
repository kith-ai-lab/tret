// Run with `npm test`. The fragment Microsoft redirects the Teams link popup back with.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { parseLinkHash } from '../src/teams/linkHash.ts'

test('id_token and state', () => {
  assert.deepEqual(parseLinkHash('#id_token=aaa.bbb.ccc&state=st%2B1'), {
    kind: 'token',
    idToken: 'aaa.bbb.ccc',
    state: 'st+1',
  })
})

test('an error with its description', () => {
  assert.deepEqual(parseLinkHash('#error=access_denied&error_description=User+cancelled%3A+AADSTS65004'), {
    kind: 'error',
    error: 'access_denied',
    description: 'User cancelled: AADSTS65004',
  })
})

test('an error wins over a token, and a bare error has an empty description', () => {
  assert.deepEqual(parseLinkHash('#error=server_error&id_token=x&state=y'), {
    kind: 'error',
    error: 'server_error',
    description: '',
  })
})

test('empty, missing pieces and unrelated fragments are none', () => {
  for (const h of ['', '#', '#id_token=only', '#state=only', '#section-2']) {
    assert.deepEqual(parseLinkHash(h), { kind: 'none' }, h)
  }
})
