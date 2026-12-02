/** Microsoft Teams tab bootstrap. Everything here is reached only when the page
 *  is framed; the TeamsJS SDK is loaded with a dynamic `import()` so it is a
 *  separate chunk that normal (non-Teams) users never download. */

import { BRAND, LIGHT_ONLY } from '../brand'
import { themeAttributes, themeFollower } from './theme'
import { cleanLinkHints, type LinkHints } from './linkParams'
import { safeSubPagePath } from './subPage'
import {
  clearTeamsSession,
  refreshTeamsSession,
  registerTeamsRefresh,
  setTeamsSession,
  teamsSessionExpiresAt,
} from './session'

export type TeamsInit = 'not-teams' | 'ready' | 'needs-link' | 'error'

type TeamsJs = typeof import('@microsoft/teams-js')

const INIT_TIMEOUT_MS = 4000
const REFRESH_LEAD_MS = 5 * 60 * 1000
const MIN_REFRESH_DELAY_MS = 30 * 1000

let sdk: Promise<TeamsJs> | null = null
let lastError = ''
let refreshTimer: ReturnType<typeof setTimeout> | null = null

/** The message behind the last `'error'` result, for display. */
export function teamsInitError(): string {
  return lastError
}

export function loadTeamsJs(): Promise<TeamsJs> {
  return (sdk ??= import('@microsoft/teams-js'))
}

/** `app.initialize()` raced against a timeout: a framed page that is not
 *  actually inside Teams never answers. Throws on timeout or failure. */
export async function initializeTeamsJs(): Promise<TeamsJs> {
  const teams = await loadTeamsJs()
  let timer: ReturnType<typeof setTimeout> | undefined
  try {
    await Promise.race([
      teams.app.initialize(),
      new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new Error('Teams did not respond')), INIT_TIMEOUT_MS)
      }),
    ])
  } finally {
    if (timer) clearTimeout(timer)
  }
  return teams
}

// ── Theme ───────────────────────────────────────────────────────────────────

/** Put the host's theme on `<html>` through the app's own mechanism: the `data-theme`
 *  attribute (App.tsx's useTheme and index.html use the same one), without writing
 *  the stored preference. The theme toggle is hidden inside Teams, so the host
 *  always decides here. A light-only brand has no dark palette, so its layer is
 *  dropped while the host is dark (see `themeAttributes`). */
export function applyTeamsTheme(theme: string | undefined): void {
  const root = document.documentElement
  const attrs = themeAttributes(theme, BRAND, LIGHT_ONLY)
  if (attrs.theme) root.setAttribute('data-theme', attrs.theme)
  else root.removeAttribute('data-theme')
  if (attrs.brand) root.setAttribute('data-brand', attrs.brand)
  else root.removeAttribute('data-brand')
}

async function followHostTheme(teams: TeamsJs): Promise<void> {
  // The change handler first, on its own: it must not depend on the context call.
  // A change that arrives while the context call is pending wins over its older value.
  const follower = themeFollower(applyTeamsTheme)
  try {
    teams.app.registerOnThemeChangeHandler((theme) => follower.fromChange(theme))
  } catch {
    /* an old host without the handler: the theme at start-up still applies */
  }
  try {
    const context = await teams.app.getContext()
    follower.fromContext(context.app.theme)
  } catch {
    /* no context: keep whatever the page already has */
  }
}

const SUBPAGE_FLAG_KEY = 'tret-subpage-applied'

/** A card deep link carries the path to show in `page.subPageId`. Applied once
 *  per tab session, at startup, before the router mounts, so the SPA opens on
 *  it; later reloads and in-app navigation keep wherever the person went. */
async function followSubPage(teams: TeamsJs): Promise<void> {
  try {
    if (sessionStorage.getItem(SUBPAGE_FLAG_KEY) === '1') return
    const context = await teams.app.getContext()
    const path = safeSubPagePath(context.page?.subPageId)
    if (path) {
      sessionStorage.setItem(SUBPAGE_FLAG_KEY, '1')
      window.history.replaceState(null, '', path)
    }
  } catch {
    /* no context or storage blocked: open on the home page */
  }
}

// ── Session exchange ────────────────────────────────────────────────────────

export class TeamsAuthError extends Error {
  status: number
  code: string | null
  constructor(status: number, message: string, code: string | null) {
    super(message)
    this.status = status
    this.code = code
  }
}

async function postJson(path: string, body: unknown): Promise<unknown> {
  const res = await fetch(`/api${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (res.ok) return await res.json()
  let message = `${res.status} ${res.statusText}`
  let code: string | null = null
  try {
    const data: unknown = await res.json()
    const detail = data && typeof data === 'object' ? (data as { detail?: unknown }).detail : undefined
    if (typeof detail === 'string') message = detail
    else if (detail && typeof detail === 'object') {
      const d = detail as { code?: unknown; message?: unknown }
      if (typeof d.code === 'string') code = d.code
      if (typeof d.message === 'string') message = d.message
    }
  } catch {
    /* non-JSON error body */
  }
  throw new TeamsAuthError(res.status, message, code)
}

function adoptSession(data: unknown): void {
  const d = data as { session_token?: unknown; expires_in?: unknown }
  if (typeof d?.session_token !== 'string') throw new Error('Unexpected response from the server')
  const expiresIn = typeof d.expires_in === 'number' ? d.expires_in : 3600
  setTeamsSession(d.session_token, expiresIn)
  scheduleRefresh()
}

/** Exchange a fresh Entra token for a tret session, store it, and arrange its
 *  renewal. */
async function exchange(teams: TeamsJs): Promise<void> {
  const token = await teams.authentication.getAuthToken()
  adoptSession(await postJson('/auth/teams/session', { token }))
  registerTeamsRefresh(async () => {
    const fresh = await teams.authentication.getAuthToken()
    adoptSession(await postJson('/auth/teams/session', { token: fresh }))
  })
}

function scheduleRefresh(): void {
  if (refreshTimer) clearTimeout(refreshTimer)
  const delay = Math.max(teamsSessionExpiresAt() - Date.now() - REFRESH_LEAD_MS, MIN_REFRESH_DELAY_MS)
  refreshTimer = setTimeout(() => {
    refreshTimer = null
    // Success reschedules itself (adoptSession); on failure the 401 path retries.
    void refreshTeamsSession()
  }, delay)
}

export function teardownTeamsSession(): void {
  if (refreshTimer) clearTimeout(refreshTimer)
  refreshTimer = null
  clearTeamsSession()
}

/** Run the session exchange again (after the link popup closed). Needs TeamsJS
 *  to be initialised already, which `initTeams` did. */
export async function reestablishTeamsSession(): Promise<TeamsInit> {
  return establishSession(await loadTeamsJs())
}

/** Who Teams says is signed in: pre-selects that account in the link popup, and
 *  lets the server check the picked account is the same one. */
export async function teamsLinkHints(): Promise<LinkHints> {
  try {
    const context = (await (await loadTeamsJs()).app.getContext()) as {
      user?: { loginHint?: string; userPrincipalName?: string; id?: string; tenant?: { id?: string } }
    }
    const u = context.user
    return cleanLinkHints({
      loginHint: u?.loginHint ?? u?.userPrincipalName,
      tenantId: u?.tenant?.id,
      objectId: u?.id,
    })
  } catch {
    return {}
  }
}

async function establishSession(teams: TeamsJs): Promise<TeamsInit> {
  try {
    await exchange(teams)
    return 'ready'
  } catch (err) {
    if (err instanceof TeamsAuthError && err.status === 403 && err.code === 'teams_not_linked') {
      return 'needs-link'
    }
    lastError = describe(err)
    return 'error'
  }
}

function describe(err: unknown): string {
  if (err instanceof Error && err.message) return err.message
  if (typeof err === 'string' && err) return err
  if (err && typeof err === 'object') {
    const e = err as { message?: unknown; errorCode?: unknown }
    if (typeof e.message === 'string' && e.message) return e.message
  }
  return 'Could not sign in through Microsoft Teams.'
}

const TEAMS_FLAG_KEY = 'tret-in-teams'

function forgetTeamsFlag(): void {
  try {
    sessionStorage.removeItem(TEAMS_FLAG_KEY)
  } catch {
    /* storage blocked */
  }
}

/** Teams desktop and web frame the tab; Teams mobile loads it as a top-level
 *  WebView, so the manifest's tab URL carries `?inTeams=1`. The flag is
 *  remembered for the browser session (a boolean, not a secret) so in-app
 *  navigation and reloads, which drop the query, stay in Teams mode. */
function shouldTryTeams(): boolean {
  if (window.self !== window.top) return true
  try {
    if (new URLSearchParams(window.location.search).get('inTeams') === '1') {
      sessionStorage.setItem(TEAMS_FLAG_KEY, '1')
      return true
    }
    return sessionStorage.getItem(TEAMS_FLAG_KEY) === '1'
  } catch {
    return new URLSearchParams(window.location.search).get('inTeams') === '1'
  }
}

/** Decide what to render. `'not-teams'` (not framed, or Teams never answers)
 *  leaves the normal app untouched. */
export async function initTeams(): Promise<TeamsInit> {
  if (!shouldTryTeams()) return 'not-teams'
  let teams: TeamsJs
  try {
    teams = await initializeTeamsJs()
  } catch {
    forgetTeamsFlag()
    return 'not-teams'
  }
  // Teams shows its own loading spinner until the app says it is up.
  teams.app.notifyAppLoaded()
  teams.app.notifySuccess()
  await followHostTheme(teams)
  await followSubPage(teams)
  return establishSession(teams)
}
