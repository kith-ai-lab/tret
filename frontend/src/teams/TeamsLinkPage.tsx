import { useQuery } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'

import { api, ApiError } from '../api/client'
import { Wordmark } from '../components/shared/Wordmark'
import { initializeTeamsJs } from './bootstrap'
import { parseLinkHash } from './linkHash'
import { hintsFromSearch, sanitizeErrorCode } from './linkParams'

type Teams = Awaited<ReturnType<typeof initializeTeamsJs>>
type Phase =
  | { name: 'confirm' }
  | { name: 'working'; label: string }
  | { name: 'done'; inTeams: boolean }
  | { name: 'error'; message: string }
  | { name: 'wrong-account'; message: string }

const MICROSOFT_LOGIN_ORIGIN = 'https://login.microsoftonline.com'

/** `/teams/link`: runs in the sign-in popup Teams opens (a normal first-party
 *  window, cookie session; App.tsx shows the login form first when signed out).
 *
 *  1. Back from Microsoft (`#id_token=…&state=…`): clear the fragment at once,
 *     POST it to bind the Microsoft account to this tret account, report back.
 *  2. Otherwise: ask first, and only on a click start the Microsoft sign-in.
 *
 *  Works outside Teams too (TeamsJS then never initialises and no notify call is
 *  made). The id_token and state are never logged or displayed. */
export function TeamsLinkPage() {
  const meQuery = useQuery({ queryKey: ['me'], queryFn: api.me, staleTime: Infinity })
  const [phase, setPhase] = useState<Phase>({ name: 'confirm' })
  const started = useRef(false)
  // TeamsJS init runs once; it resolves null outside Teams (after its timeout).
  const teamsRef = useRef<Promise<Teams | null> | null>(null)
  teamsRef.current ??= initializeTeamsJs().catch(() => null)

  const finish = async (ok: boolean, message?: string) => {
    const teams = await teamsRef.current
    try {
      if (ok) teams?.authentication.notifySuccess('linked')
      else teams?.authentication.notifyFailure(message ?? 'failed')
    } catch {
      /* popup already closing */
    }
    setPhase(ok ? { name: 'done', inTeams: teams !== null } : { name: 'error', message: message ?? 'failed' })
  }

  useEffect(() => {
    if (started.current) return // StrictMode double-invoke: complete once only
    started.current = true
    const parsed = parseLinkHash(window.location.hash)
    if (parsed.kind === 'none') return
    // Keep the token out of the address bar and history.
    window.history.replaceState(null, '', window.location.pathname + window.location.search)
    if (parsed.kind === 'error') {
      // `error_description` is attacker-controllable text: never rendered.
      const code = sanitizeErrorCode(parsed.error)
      void finish(false, `Microsoft sign-in did not complete.${code ? ` (${code})` : ''}`)
      return
    }
    setPhase({ name: 'working', label: 'Connecting…' })
    api
      .completeTeamsLink({ id_token: parsed.idToken, state: parsed.state })
      .then(() => finish(true))
      .catch((err: unknown) => {
        const detail = err instanceof ApiError ? (err.detail as { code?: unknown; message?: unknown } | undefined) : undefined
        if (detail && typeof detail === 'object' && detail.code === 'teams_wrong_account') {
          // Not a failure of the popup: let the person pick again. No notify call.
          const text = typeof detail.message === 'string' ? detail.message : 'That is not the Microsoft account signed in to Teams.'
          setPhase({ name: 'wrong-account', message: text })
          return
        }
        return finish(false, err instanceof Error ? err.message : 'Could not connect your account.')
      })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const begin = async () => {
    setPhase({ name: 'working', label: 'Opening Microsoft sign-in…' })
    try {
      const { authorize_url } = await api.teamsLinkStart(hintsFromSearch(window.location.search))
      if (new URL(authorize_url).origin !== MICROSOFT_LOGIN_ORIGIN) {
        throw new Error('The server returned an unexpected sign-in address.')
      }
      window.location.assign(authorize_url)
    } catch (err) {
      setPhase({ name: 'error', message: err instanceof Error ? err.message : 'Could not start the sign-in.' })
    }
  }

  return (
    <div className="login-wrap">
      <div className="login-card">
        <div className="sidebar-brand" style={{ padding: '0 0 6px' }}>
          <Wordmark size={26} />
        </div>
        {phase.name === 'confirm' && (
          <div className="stack" style={{ gap: 14 }}>
            <div className="mono-body" style={{ lineHeight: 1.6 }}>
              Connect your Microsoft account to the tret account {meQuery.data?.email ?? ''}?
            </div>
            <div className="fine-print">You will be asked to pick your Microsoft account.</div>
            <button type="button" className="btn btn-primary" onClick={() => void begin()}>
              Continue with Microsoft
            </button>
          </div>
        )}
        {phase.name === 'working' && <div className="mono-label pulse">{phase.label}</div>}
        {phase.name === 'done' && (
          <div className="mono-body">
            {phase.inTeams
              ? 'Connected. You can close this window.'
              : 'Connected. Return to Microsoft Teams and reopen the tret tab.'}
          </div>
        )}
        {phase.name === 'error' && <div className="error-text">{phase.message}</div>}
        {phase.name === 'wrong-account' && (
          <div className="stack" style={{ gap: 14 }}>
            <div className="error-text">{phase.message}</div>
            <button type="button" className="btn btn-primary" onClick={() => setPhase({ name: 'confirm' })}>
              Try again
            </button>
          </div>
        )}
      </div>
    </div>
  )
}
