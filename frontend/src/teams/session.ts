/** Microsoft Teams tab session state. Plain module state with no React and no
 *  TeamsJS import, so `api/client.ts` can depend on it at no cost.
 *
 *  Inside a Teams tab the app is a cross-site iframe and the browser withholds
 *  the `tret_session` cookie, so Teams mode authenticates with a bearer session
 *  token (`tts_…`) held in memory only: never localStorage or sessionStorage.
 *  Outside Teams mode nothing here has any effect (`authHeaders()` is `{}` and
 *  `teamsFetch` is a plain `fetch`).
 *
 *  The selected workspace id is not a secret, so it may persist in localStorage;
 *  it travels as `X-Tret-Workspace` because a bearer caller has no cookie `wid`. */

const WORKSPACE_KEY = 'tret-teams-workspace'

interface SessionState {
  active: boolean
  token: string | null
  expiresAt: number
  refresh: (() => Promise<void>) | null
  inflight: Promise<boolean> | null
}

const state: SessionState = { active: false, token: null, expiresAt: 0, refresh: null, inflight: null }

// In-memory copy so a blocked or absent localStorage still works for the session.
let memoryWorkspace: string | null | undefined

export function isTeamsMode(): boolean {
  return state.active
}

export function setTeamsSession(token: string, expiresInSeconds: number): void {
  state.active = true
  state.token = token
  state.expiresAt = Date.now() + expiresInSeconds * 1000
}

export function clearTeamsSession(): void {
  state.active = false
  state.token = null
  state.expiresAt = 0
  state.refresh = null
  state.inflight = null
  memoryWorkspace = undefined
}

/** Epoch milliseconds at which the current token expires (0 when none). */
export function teamsSessionExpiresAt(): number {
  return state.expiresAt
}

export function getTeamsWorkspaceId(): string | null {
  if (memoryWorkspace !== undefined) return memoryWorkspace
  try {
    memoryWorkspace = globalThis.localStorage?.getItem(WORKSPACE_KEY) || null
  } catch {
    memoryWorkspace = null
  }
  return memoryWorkspace
}

export function setTeamsWorkspaceId(id: string | null): void {
  memoryWorkspace = id
  try {
    if (id) globalThis.localStorage?.setItem(WORKSPACE_KEY, id)
    else globalThis.localStorage?.removeItem(WORKSPACE_KEY)
  } catch {
    /* storage blocked: the in-memory copy still serves this session */
  }
}

/** Headers every API call carries in Teams mode; `{}` otherwise. */
export function authHeaders(): Record<string, string> {
  if (!state.active || !state.token) return {}
  const headers: Record<string, string> = { Authorization: `Bearer ${state.token}` }
  const workspace = getTeamsWorkspaceId()
  if (workspace) headers['X-Tret-Workspace'] = workspace
  return headers
}

/** Register how to mint a fresh session token (set by the bootstrap). */
export function registerTeamsRefresh(fn: (() => Promise<void>) | null): void {
  state.refresh = fn
}

/** Refresh the session token. Single-flight: concurrent callers share one
 *  attempt. Resolves false (never throws) when there is no refresher or it fails. */
export function refreshTeamsSession(): Promise<boolean> {
  if (!state.active || !state.refresh) return Promise.resolve(false)
  if (state.inflight) return state.inflight
  const run = state.refresh
  const attempt = run().then(
    () => true,
    () => false,
  )
  state.inflight = attempt
  void attempt.then(() => {
    if (state.inflight === attempt) state.inflight = null
  })
  return attempt
}

function withAuth(init: RequestInit): RequestInit {
  const extra = authHeaders()
  if (Object.keys(extra).length === 0) return init
  const headers = new Headers(init.headers)
  for (const [k, v] of Object.entries(extra)) headers.set(k, v)
  return { ...init, headers }
}

type FetchInput = string | URL | Request

/** Pure decision: may the bearer token go to this URL? Only same-origin
 *  requests (resolved against `base`, the page's own URL) get it: the token must
 *  never reach another host. An unresolvable URL gets nothing. */
export function isSameOriginRequest(input: FetchInput, base: string): boolean {
  try {
    const raw = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
    return new URL(raw, base).origin === new URL(base).origin
  } catch {
    return false
  }
}

/** `fetch` that adds the Teams bearer + workspace headers, and in Teams mode
 *  retries once after a refresh when the API answers 401. Outside Teams mode, or
 *  for a request to another origin, it is exactly `fetch(input, init)`: no added
 *  headers and no refresh/retry. */
export async function teamsFetch(input: FetchInput, init: RequestInit = {}): Promise<Response> {
  const base = globalThis.location?.href ?? ''
  if (!state.active || !isSameOriginRequest(input, base)) return fetch(input, init)
  const res = await fetch(input, withAuth(init))
  if (res.status !== 401) return res
  if (!(await refreshTeamsSession())) return res
  return fetch(input, withAuth(init))
}

/** In Teams mode there is no cookie `wid`. The server (`GET /auth/me`) follows
 *  the `X-Tret-Workspace` header, falling back to its default when the stored id
 *  is no longer a membership, so the workspace it reports is the one to keep:
 *  remember it as the selection (it becomes the header). Outside Teams mode the
 *  user is returned untouched. */
export function adoptTeamsWorkspace<U extends { current_workspace_id: string | null }>(user: U): U {
  if (state.active && user.current_workspace_id) setTeamsWorkspaceId(user.current_workspace_id)
  return user
}
