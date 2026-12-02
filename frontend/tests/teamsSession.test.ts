// Run with `npm test`. In-memory Teams session state and request headers.
import { test, beforeEach } from 'node:test'
import assert from 'node:assert/strict'
import {
  adoptTeamsWorkspace,
  authHeaders,
  clearTeamsSession,
  isSameOriginRequest,
  isTeamsMode,
  registerTeamsRefresh,
  setTeamsSession,
  setTeamsWorkspaceId,
  teamsFetch,
  teamsSessionExpiresAt,
} from '../src/teams/session.ts'

beforeEach(() => clearTeamsSession())

test('outside Teams mode there are no auth headers', () => {
  assert.equal(isTeamsMode(), false)
  assert.deepEqual(authHeaders(), {})
})

test('a session adds the bearer token; a workspace adds its header', () => {
  setTeamsSession('tts_abc', 3600)
  assert.equal(isTeamsMode(), true)
  assert.deepEqual(authHeaders(), { Authorization: 'Bearer tts_abc' })
  setTeamsWorkspaceId('w-1')
  assert.deepEqual(authHeaders(), { Authorization: 'Bearer tts_abc', 'X-Tret-Workspace': 'w-1' })
})

test('expiry is recorded from expires_in', () => {
  const before = Date.now()
  setTeamsSession('tts_abc', 3600)
  assert.ok(teamsSessionExpiresAt() >= before + 3_600_000)
})

test('clearTeamsSession resets everything', () => {
  setTeamsSession('tts_abc', 3600)
  setTeamsWorkspaceId('w-1')
  clearTeamsSession()
  assert.equal(isTeamsMode(), false)
  assert.deepEqual(authHeaders(), {})
  assert.equal(teamsSessionExpiresAt(), 0)
})

const user = { role: 'analyst', current_workspace_id: 'w-server' as string | null }

test('adoptTeamsWorkspace leaves the user and the stored id alone outside Teams mode', () => {
  assert.equal(adoptTeamsWorkspace(user), user)
  assert.deepEqual(authHeaders(), {})
})

test('adoptTeamsWorkspace remembers the workspace the server reports', () => {
  setTeamsSession('tts_abc', 3600)
  setTeamsWorkspaceId('w-gone') // no longer a membership: the server answers with its default
  assert.equal(adoptTeamsWorkspace(user), user)
  assert.equal(authHeaders()['X-Tret-Workspace'], 'w-server')
})

test('isSameOriginRequest only accepts the page origin', () => {
  const base = 'https://app.test/chat?x=1'
  assert.equal(isSameOriginRequest('/api/me', base), true)
  assert.equal(isSameOriginRequest('https://app.test/api/me', base), true)
  assert.equal(isSameOriginRequest(new URL('https://app.test/a'), base), true)
  assert.equal(isSameOriginRequest(new Request('https://app.test/a'), base), true)
  assert.equal(isSameOriginRequest('https://evil.test/api/me', base), false)
  assert.equal(isSameOriginRequest('http://app.test/api/me', base), false)
  assert.equal(isSameOriginRequest('//evil.test/x', base), false)
  assert.equal(isSameOriginRequest(new Request('https://evil.test/a'), base), false)
  assert.equal(isSameOriginRequest('/x', 'not a url'), false)
})

// ── teamsFetch: headers, 401 refresh single-flight, single retry ─────────────

interface Call {
  url: string
  auth: string | null
}

function installFetch(respond: (call: Call, n: number) => number) {
  const calls: Call[] = []
  const original = globalThis.fetch
  globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
    const headers = new Headers(init?.headers)
    const call = { url: String(input), auth: headers.get('authorization') }
    calls.push(call)
    return new Response('{}', { status: respond(call, calls.length) })
  }) as typeof fetch
  ;(globalThis as { location?: unknown }).location = { href: 'https://app.test/', origin: 'https://app.test' }
  return {
    calls,
    restore: () => {
      globalThis.fetch = original
      delete (globalThis as { location?: unknown }).location
    },
  }
}

test('teamsFetch outside Teams mode is a plain fetch with no added headers', async () => {
  const f = installFetch(() => 200)
  try {
    await teamsFetch('/api/x')
    assert.deepEqual(f.calls, [{ url: '/api/x', auth: null }])
  } finally {
    f.restore()
  }
})

test('teamsFetch never sends the token to another origin and does not refresh', async () => {
  const f = installFetch(() => 401)
  let refreshed = 0
  setTeamsSession('tts_old', 3600)
  registerTeamsRefresh(async () => {
    refreshed++
  })
  try {
    const res = await teamsFetch('https://other.test/api/x')
    assert.equal(res.status, 401)
    assert.deepEqual(f.calls, [{ url: 'https://other.test/api/x', auth: null }])
    assert.equal(refreshed, 0)
  } finally {
    f.restore()
  }
})

test('concurrent 401s share one refresh, and each request retries exactly once', async () => {
  let token = 'tts_old'
  const f = installFetch((call) => (call.auth === 'Bearer tts_new' ? 200 : 401))
  let refreshes = 0
  setTeamsSession(token, 3600)
  registerTeamsRefresh(async () => {
    refreshes++
    await new Promise((r) => setTimeout(r, 10))
    token = 'tts_new'
    setTeamsSession(token, 3600)
  })
  try {
    const results = await Promise.all([teamsFetch('/api/a'), teamsFetch('/api/b'), teamsFetch('/api/c')])
    assert.deepEqual(
      results.map((r) => r.status),
      [200, 200, 200],
    )
    assert.equal(refreshes, 1)
    assert.equal(f.calls.length, 6) // three first tries + three retries
  } finally {
    f.restore()
  }
})

test('a request that still gets 401 after the refresh is retried only once', async () => {
  const f = installFetch(() => 401)
  let refreshes = 0
  setTeamsSession('tts_old', 3600)
  registerTeamsRefresh(async () => {
    refreshes++
  })
  try {
    const res = await teamsFetch('/api/a')
    assert.equal(res.status, 401)
    assert.equal(f.calls.length, 2)
    assert.equal(refreshes, 1)
  } finally {
    f.restore()
  }
})

test('when the refresh fails the original 401 comes back with no retry', async () => {
  const f = installFetch(() => 401)
  setTeamsSession('tts_old', 3600)
  registerTeamsRefresh(async () => {
    throw new Error('no token')
  })
  try {
    const res = await teamsFetch('/api/a')
    assert.equal(res.status, 401)
    assert.equal(f.calls.length, 1)
    // A later 401 may try again: the failed attempt is not cached.
    await teamsFetch('/api/a')
    assert.equal(f.calls.length, 2)
  } finally {
    f.restore()
  }
})
