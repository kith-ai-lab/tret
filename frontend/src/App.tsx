import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Wordmark } from './components/shared/Wordmark'
import { useEffect, useRef, useState } from 'react'
import { NavLink, useLocation } from 'react-router-dom'

import { api, ApiError, type User } from './api/client'
import { LIGHT_ONLY } from './brand'
import { ErrorBoundary } from './components/shared/ErrorBoundary'
import { FirstRunSetup } from './components/shared/FirstRunSetup'
import { normalizeEdition, visibleNav } from './edition'
import { AppRoutes } from './router'
import { isTeamsMode } from './teams/session'
import { TeamsErrorScreen } from './teams/TeamsScreens'
import { TeamsLinkPage } from './teams/TeamsLinkPage'
import { Login } from './views/Login'

type Theme = 'light' | 'dark'
const THEME_KEY = 'tret-theme'

// Mirrors the inline script in index.html <head>, which already applied the
// stored preference before first paint — this just brings React's state in
// sync with whatever's on <html> so the toggle reflects reality on mount.
// A light-only brand pins light and never writes the stored preference, so the
// user's choice survives for the open-source build.
function useTheme(): [Theme, () => void] {
  const [theme, setTheme] = useState<Theme>(() =>
    !LIGHT_ONLY && document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light',
  )

  useEffect(() => {
    // Inside Teams the host owns the theme (teams/bootstrap.ts sets it): leave
    // <html> and the stored preference alone.
    if (LIGHT_ONLY || isTeamsMode()) return
    if (theme === 'dark') {
      document.documentElement.setAttribute('data-theme', 'dark')
    } else {
      document.documentElement.removeAttribute('data-theme')
    }
    localStorage.setItem(THEME_KEY, theme)
  }, [theme])

  return [theme, () => setTheme((t) => (t === 'dark' ? 'light' : 'dark'))]
}

type NavCountKey = 'approvals' | 'deliverables'


export default function App() {
  const queryClient = useQueryClient()
  const location = useLocation()
  const [theme, toggleTheme] = useTheme()
  const meQuery = useQuery({
    queryKey: ['me'],
    queryFn: api.me,
    retry: false,
    staleTime: Infinity,
  })

  if (meQuery.isLoading) {
    return (
      <div className="login-wrap">
        <div className="mono-label pulse">loading…</div>
      </div>
    )
  }

  if (meQuery.isError || !meQuery.data) {
    // A Teams tab never shows the login form: Teams owns identity, so a dead
    // session (refresh failed) is a retry, not a sign-in.
    if (isTeamsMode()) {
      return <TeamsErrorScreen title="Session ended" message="Your tret session ended. Reload to sign in again." />
    }
    return <Login onLogin={() => queryClient.invalidateQueries({ queryKey: ['me'] })} />
  }

  // The sign-in popup Teams opens to link accounts: a bare page, no app shell.
  if (location.pathname === '/teams/link') return <TeamsLinkPage />

  return (
    <div className="app-shell">
      <Sidebar
        user={meQuery.data}
        theme={theme}
        onToggleTheme={toggleTheme}
        onLogout={async () => {
          // Local session first (the cookie always needs clearing), then hand
          // off to the IdP's own end-session endpoint when the backend names
          // one — `both` mode has no single "next place" to send a user after
          // an IdP logout, so it never sets this and the redirect is skipped.
          const result = await api.logout()
          queryClient.clear()
          if (result.oidc_logout_url) {
            window.location.href = result.oidc_logout_url
          }
        }}
      />
      {/* Column, not just <Main/>: the first-run setup banner sits above every
          view (chat's full-bleed layout included) without living inside any of
          them. It renders nothing on a configured install. */}
      <div className="main-col">
        <FirstRunSetup />
        <Main />
      </div>
    </div>
  )
}

function Main() {
  // The chat route owns its full viewport (its own scroll + pinned composer),
  // so drop the standard content padding there.
  const location = useLocation()
  const isChat = location.pathname === '/'
  return (
    <main className={`main${isChat ? ' main--chat' : ''}`}>
      {/* Keyed on the path so a crashed view resets when the user navigates
          away; the sidebar and workspace switcher sit outside it and stay usable. */}
      <ErrorBoundary key={location.pathname}>
        <AppRoutes />
      </ErrorBoundary>
    </main>
  )
}

function Sidebar({
  user,
  theme,
  onToggleTheme,
  onLogout,
}: {
  user: User
  theme: 'light' | 'dark'
  onToggleTheme: () => void
  onLogout: () => void
}) {
  const counts = useNavCounts()
  const edition = normalizeEdition(user.edition)
  return (
    <aside className="sidebar">
      <div className="sidebar-brand">
        <Wordmark size={20} />
      </div>
      {user.workspaces.length >= 1 && <WorkspaceSwitcher user={user} />}
      <nav>
        {visibleNav(edition).map((n) => (
          <NavLink key={n.to} to={n.to} end={n.to === '/'}>
            <span>{n.label}</span>
            {n.count && <NavCount count={counts[n.count]} what={n.count} />}
          </NavLink>
        ))}
        {edition !== 'cohort' && <MarketplaceReviewNavItem />}
        {edition !== 'cohort' && <EvaluationNavItem />}
      </nav>
      {!LIGHT_ONLY && !isTeamsMode() && (
        <button
          type="button"
          className="theme-toggle"
          onClick={onToggleTheme}
          title={theme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme'}
        >
          <span aria-hidden="true">{theme === 'dark' ? '☾' : '☀'}</span>
          {theme === 'dark' ? 'Dark' : 'Light'}
        </button>
      )}
      <div className="sidebar-footer">
        <div className="who" title={user.email}>
          {user.display_name}
        </div>
        <div className="role">{user.role}</div>
        {!isTeamsMode() && (
          <button className="btn btn-sm" onClick={onLogout}>
            Log out
          </button>
        )}
      </div>
    </aside>
  )
}

/** Items waiting on a person, for the sidebar badges.
 *
 *  Both queries share their keys with the pages themselves (Approvals'
 *  `['findings', 'draft']` tab, Deliverables' `['deliverables']`), so a
 *  decision made on either page — which invalidates those keys — updates the
 *  badge at once instead of waiting for the poll. The poll only covers work
 *  arriving from elsewhere (a run finishing in another tab, a teammate).
 *  `GET /findings` returns at most 100 rows by default, hence the "99+" cap.
 *  Deliverables counts deliverables with at least one section still in draft:
 *  the ones whose document isn't complete until someone approves. */
function useNavCounts(): Record<NavCountKey, number> {
  const poll = { refetchInterval: 30_000, retry: false } as const
  const draftsQuery = useQuery({
    queryKey: ['findings', 'draft'],
    queryFn: () => api.listFindings({ status: 'draft' }),
    ...poll,
  })
  const deliverablesQuery = useQuery({ queryKey: ['deliverables'], queryFn: api.listDeliverables, ...poll })
  return {
    approvals: draftsQuery.data?.length ?? 0,
    deliverables: (deliverablesQuery.data ?? []).filter((d) => d.draft_count > 0).length,
  }
}

function NavCount({ count, what }: { count: number; what: NavCountKey }) {
  if (count <= 0) return null
  const label =
    what === 'approvals'
      ? `${count} awaiting a decision`
      : `${count} deliverable${count === 1 ? '' : 's'} with sections awaiting approval`
  return (
    <span className="nav-count" title={label} aria-label={label}>
      {count >= 100 ? '99+' : count}
    </span>
  )
}

/** The Marketplace review nav item only exists at all for someone who can use
 *  it: `GET /api/marketplace/review/queue` 404s wholesale where the cloud
 *  extension is not loaded (self-host) and 403s for any authenticated user
 *  who is not Kith review staff, same capability-gate posture as
 *  BillingSection. A route still exists for it (router.tsx) so a direct link
 *  still works for staff; this is only about whether everyone else sees an
 *  entry that would just 403/404 for them. */
function MarketplaceReviewNavItem() {
  const probeQuery = useQuery({ queryKey: ['review-queue'], queryFn: api.reviewQueue, retry: false })
  if (!probeQuery.isSuccess) return null
  return <NavLink to="/marketplace-review">Marketplace review</NavLink>
}

/** The Evaluation nav item exists only where `GET /api/eval/tournaments`
 *  succeeds (it 404s while the evaluation feature setting is off). */
function EvaluationNavItem() {
  // Any one of tournaments, credibility, divergence or drafts being on is enough: the page shows whichever sections are enabled.
  const probeQuery = useQuery({ queryKey: ['eval-tournaments'], queryFn: api.evalTournaments, retry: false })
  const credProbe = useQuery({ queryKey: ['eval-cred-passes'], queryFn: api.evalCredPasses, retry: false })
  const divProbe = useQuery({ queryKey: ['eval-div-sets'], queryFn: api.evalDivSets, retry: false })
  const triadProbe = useQuery({ queryKey: ['triad-drafts'], queryFn: api.triadDrafts, retry: false })
  if (!probeQuery.isSuccess && !credProbe.isSuccess && !divProbe.isSuccess && !triadProbe.isSuccess) return null
  return <NavLink to="/evaluation">Evaluation</NavLink>
}

// ── Workspace switcher ───────────────────────────────────────────────────
// Sits above the nav: the current workspace (with a personal/team hint),
// opening onto every workspace this user belongs to plus a "create team"
// action. Switching re-mints the session cookie server-side, and the endpoint
// returns the fresh `me`: that goes straight into the ['me'] cache (so the
// sidebar and every `me` reader update with no reload — `me` is staleTime
// Infinity, so a plain clear would leave it stale), and every *other* query is
// reset, since all workspace-scoped data (runs, findings, documents, …) is
// stale the instant the active workspace changes.

function WorkspaceSwitcher({ user }: { user: User }) {
  const queryClient = useQueryClient()
  const [open, setOpen] = useState(false)
  const wrapRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) setOpen(false)
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  const adopt = (data: User) => {
    queryClient.setQueryData(['me'], data)
    queryClient.resetQueries({ predicate: (q) => q.queryKey[0] !== 'me' })
  }

  const switchMutation = useMutation({
    mutationFn: (workspaceId: string) => api.switchWorkspace(workspaceId),
    onSuccess: adopt,
  })

  const createMutation = useMutation({
    mutationFn: (name: string) => api.createWorkspace(name),
    onSuccess: adopt,
  })

  const current = user.workspaces.find((w) => w.id === user.current_workspace_id)
  const switchError = switchMutation.error as ApiError | null
  const createError = createMutation.error as ApiError | null
  const pending = switchMutation.isPending || createMutation.isPending

  const createTeam = () => {
    const name = window.prompt('Name your team workspace')
    if (name && name.trim()) {
      setOpen(false)
      createMutation.mutate(name.trim())
    }
  }

  return (
    <div className="workspace-switcher" ref={wrapRef}>
      <button
        type="button"
        className="workspace-switcher-trigger"
        aria-expanded={open}
        aria-haspopup="true"
        disabled={pending}
        onClick={() => setOpen((o) => !o)}
      >
        <span className="workspace-switcher-name">
          {pending ? 'switching…' : (current?.name ?? 'select workspace')}
        </span>
        {current && <span className="workspace-switcher-kind">{current.kind}</span>}
      </button>

      {open && (
        <div className="workspace-switcher-pop" role="menu">
          {user.workspaces.map((w) => (
            <button
              key={w.id}
              type="button"
              role="menuitemradio"
              aria-checked={w.id === user.current_workspace_id}
              className={`list-item${w.id === user.current_workspace_id ? ' active' : ''}`}
              disabled={pending}
              onClick={() => {
                setOpen(false)
                if (w.id !== user.current_workspace_id) switchMutation.mutate(w.id)
              }}
            >
              {w.name}
              <span className="sub">{w.kind}</span>
            </button>
          ))}
          <button
            type="button"
            className="list-item workspace-switcher-create"
            disabled={pending}
            onClick={createTeam}
          >
            {createMutation.isPending ? 'Creating…' : '+ Create team workspace'}
          </button>
        </div>
      )}

      {(switchError || createError) && (
        <div className="error-text" style={{ marginTop: 4, fontSize: 'var(--fs-xs)' }}>
          {(switchError ?? createError)?.message}
        </div>
      )}
    </div>
  )
}
