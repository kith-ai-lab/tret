import { useMutation, useQuery } from '@tanstack/react-query'
import { Wordmark } from '../components/shared/Wordmark'
import { type FormEvent, useState } from 'react'
import { useLocation } from 'react-router-dom'

import { api } from '../api/client'

/** Sign-in screen. What it shows depends on `GET /api/auth/config`, fetched
 *  before there is any session to check:
 *
 *  - `password` — the form only (unchanged from before OIDC existed).
 *  - `oidc` — a single SSO button in place of the form; password login is
 *    rejected server-side in this mode, so there is nothing useful the form
 *    could do here.
 *  - `both` — the form, a divider, and the SSO button.
 *
 *  Whenever SSO is available there is also a "Create account" button: the
 *  same login URL with `signup=1`, which the server turns into Auth0's
 *  `screen_hint=signup` so the hosted page opens on its sign-up tab. In the
 *  cohort edition the two SSO buttons are the whole page ("Log in or create
 *  an account"): members only ever sign in through SSO. The password form is
 *  still there for the bootstrap admin, but only at `/login?password` — no
 *  link points to it, so members never see a second way in.
 *
 *  A failed config fetch falls back to the password form: a broken /config
 *  endpoint must never be the thing that locks every user out of signing in.
 *
 *  The SSO button carries `next=<current path>` so a deep link — most
 *  notably `/invite/{token}`, which App.tsx renders this same screen in
 *  place of when the visitor isn't signed in yet — survives the round trip
 *  through the identity provider and back. */
export function Login({ onLogin }: { onLogin: () => void }) {
  const location = useLocation()
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')

  const configQuery = useQuery({
    queryKey: ['auth-config'],
    queryFn: api.authConfig,
    retry: false,
  })

  const loginMutation = useMutation({
    mutationFn: () => api.login(email, password),
    onSuccess: onLogin,
  })

  const submit = (e: FormEvent) => {
    e.preventDefault()
    loginMutation.mutate()
  }

  if (configQuery.isLoading) {
    return (
      <div className="login-wrap">
        <div className="mono-label pulse">loading…</div>
      </div>
    )
  }

  const mode = configQuery.data?.auth_mode ?? 'password'
  const ssoUrl = configQuery.data?.oidc_login_url ?? null
  const showPassword = mode !== 'oidc'
  const showSso = mode !== 'password' && !!ssoUrl
  const params = new URLSearchParams(location.search)
  const passwordRequested = params.has('password')
  params.delete('password')
  const query = params.toString()
  const next = `${location.pathname}${query ? `?${query}` : ''}`
  const cohort = configQuery.data?.edition === 'cohort'
  // Cohort shows only the SSO buttons; the password form appears for an admin
  // who opens /login?password. With no SSO there is nothing to lead with, so
  // the form stays visible.
  const ssoFirst = cohort && showSso
  const formVisible = showPassword && (!ssoFirst || passwordRequested)
  const goSso = (signup: boolean) => {
    window.location.href = `${ssoUrl}?next=${encodeURIComponent(next)}${signup ? '&signup=1' : ''}`
  }

  const ssoButtons = (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
      <button
        type="button"
        className="btn btn-primary"
        style={{ width: '100%' }}
        onClick={() => goSso(false)}
      >
        {ssoFirst ? 'Log in' : 'Continue to sign in'}
      </button>
      <button type="button" className="btn" style={{ width: '100%' }} onClick={() => goSso(true)}>
        Create account
      </button>
    </div>
  )

  return (
    <div className="login-wrap">
      <div className="login-card">
        <div className="sidebar-brand" style={{ padding: '0 0 6px' }}>
          <Wordmark size={26} />
        </div>
        <div className="view-sub" style={{ marginBottom: 18 }}>
          {ssoFirst ? 'Log in or create an account' : 'analyst workbench — sign in'}
        </div>

        {ssoFirst && ssoButtons}

        {ssoFirst && formVisible && (
          <div className="login-divider">
            <span>or</span>
          </div>
        )}

        {formVisible && (
          <form onSubmit={submit}>
            <div className="field">
              <label className="mono-label">Email</label>
              <input
                type="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                autoComplete="username"
                autoFocus
                required
              />
            </div>
            <div className="field">
              <label className="mono-label">Password</label>
              <input
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                autoComplete="current-password"
                required
              />
            </div>
            {loginMutation.isError && (
              <div className="error-text" style={{ marginBottom: 12 }}>
                {(loginMutation.error as Error).message}
              </div>
            )}
            <button
              className="btn btn-primary"
              type="submit"
              disabled={loginMutation.isPending}
              style={{ width: '100%' }}
            >
              {loginMutation.isPending ? 'Signing in…' : 'Sign in'}
            </button>
          </form>
        )}

        {!ssoFirst && showPassword && showSso && (
          <div className="login-divider">
            <span>or</span>
          </div>
        )}

        {!ssoFirst && showSso && ssoButtons}

        {!showPassword && !showSso && (
          <div className="error-text">
            Sign-in is not available on this deployment — contact your administrator.
          </div>
        )}
      </div>
    </div>
  )
}
