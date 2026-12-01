// Run with `npm test`. The wire parser behind the Teams-mode run stream.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createSseParser, type SseFrame } from '../src/api/sseParser.ts'

function parseAll(chunks: string[]): SseFrame[] {
  const p = createSseParser()
  return chunks.flatMap((c) => p.feed(c))
}

test('a single frame', () => {
  assert.deepEqual(parseAll(['event: routing\ndata: {"a":1}\n\n']), [
    { event: 'routing', data: '{"a":1}', id: '' },
  ])
})

test('multi-line data is joined with newlines', () => {
  const [f] = parseAll(['event: x\ndata: one\ndata: two\ndata:\ndata: four\n\n'])
  assert.equal(f?.data, 'one\ntwo\n\nfour')
})

test('comment and keepalive lines are ignored', () => {
  assert.deepEqual(parseAll([': keepalive\n\n: another\nevent: ping\ndata: {}\n\n']), [
    { event: 'ping', data: '{}', id: '' },
  ])
})

test('an event without an event field is a message', () => {
  assert.deepEqual(parseAll(['data: hello\n\n']), [{ event: 'message', data: 'hello', id: '' }])
})

test('a frame with no data is dropped and does not leak its event name', () => {
  assert.deepEqual(parseAll(['event: ghost\n\ndata: x\n\n']), [{ event: 'message', data: 'x', id: '' }])
})

test('id is tracked and persists across later frames', () => {
  const p = createSseParser()
  const frames = [...p.feed('id: 7\ndata: a\n\n'), ...p.feed('data: b\n\n'), ...p.feed('id: 9\ndata: c\n\n')]
  assert.deepEqual(
    frames.map((f) => f.id),
    ['7', '7', '9'],
  )
  assert.equal(p.lastEventId, '9')
})

test('CRLF and bare CR line endings', () => {
  // A trailing lone CR could be half a CRLF, so the next chunk settles it.
  assert.deepEqual(parseAll(['event: a\r\ndata: 1\r\n\r\nevent: b\rdata: 2\r\r', ': next\n']), [
    { event: 'a', data: '1', id: '' },
    { event: 'b', data: '2', id: '' },
  ])
})

test('one leading space after the colon is stripped, no more', () => {
  assert.equal(parseAll(['data:  two\n\n'])[0]?.data, ' two')
  assert.equal(parseAll(['data:none\n\n'])[0]?.data, 'none')
})

test('a frame split at every possible point parses the same (including inside CRLF)', () => {
  const wire = ': hi\r\nid: 3\r\nevent: tool\r\ndata: {"n":1}\r\ndata: more\r\n\r\nevent: done\r\ndata: {}\r\n\r\n'
  const whole = parseAll([wire])
  assert.equal(whole.length, 2)
  for (let i = 1; i < wire.length; i++) {
    assert.deepEqual(parseAll([wire.slice(0, i), wire.slice(i)]), whole, `split at ${i}`)
  }
  // Byte-at-a-time, the worst case.
  assert.deepEqual(parseAll(wire.split('')), whole)
})

test('a leading byte-order mark is ignored', () => {
  assert.equal(parseAll(['﻿data: x\n\n'])[0]?.data, 'x')
})
