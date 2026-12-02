// Run with `npm test`. How the Teams host theme maps onto the page's attributes.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { hostTheme, themeAttributes, themeFollower } from '../src/teams/theme.ts'

test('Teams theme names map to light or dark', () => {
  assert.equal(hostTheme('default'), 'light')
  assert.equal(hostTheme('dark'), 'dark')
  assert.equal(hostTheme('contrast'), 'dark')
  for (const odd of [undefined, null, '', 'Dark', 'night', 3, {}]) assert.equal(hostTheme(odd), 'light', String(odd))
})

test('the open-source build just toggles data-theme', () => {
  assert.deepEqual(themeAttributes('dark', '', false), { theme: 'dark', brand: null })
  assert.deepEqual(themeAttributes('default', '', false), { theme: null, brand: null })
})

test('a light-only brand gives way to the dark palette in a dark host, and returns in a light one', () => {
  assert.deepEqual(themeAttributes('dark', 'kith-climate', true), { theme: 'dark', brand: null })
  assert.deepEqual(themeAttributes('contrast', 'kith-climate', true), { theme: 'dark', brand: null })
  assert.deepEqual(themeAttributes('default', 'kith-climate', true), { theme: null, brand: 'kith-climate' })
})

test('a brand that has its own dark palette keeps its attribute', () => {
  assert.deepEqual(themeAttributes('dark', 'other', false), { theme: 'dark', brand: 'other' })
})

test('a theme change that arrives before the context call returns is not overwritten by it', () => {
  const seen: Array<string | undefined> = []
  const follower = themeFollower((t) => seen.push(t))
  follower.fromChange('dark') // the event came first
  follower.fromContext('default') // the older context value arrives late
  assert.deepEqual(seen, ['dark'])
})

test('the context value applies when no event came first, and later events still apply', () => {
  const seen: Array<string | undefined> = []
  const follower = themeFollower((t) => seen.push(t))
  follower.fromContext('dark')
  follower.fromChange('default')
  assert.deepEqual(seen, ['dark', 'default'])
})
