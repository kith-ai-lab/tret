import { useState } from 'react'

import { Wordmark } from '../components/shared/Wordmark'
import { linkPopupQuery } from './linkParams'
import { loadTeamsJs, reestablishTeamsSession, teamsInitError, teamsLinkHints } from './bootstrap'

/** Shown instead of the app when the Microsoft account in Teams is not linked to
 *  a tret account yet. The one-time link runs in a sign-in popup (a normal
 *  first-party window with the cookie session, /teams/link); when it closes the
 *  session exchange is simply tried again. */
export function TeamsLinkPrompt({ onLinked }: { onLinked: () => void }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const connect = async () => {
    setBusy(true)
    setError(null)
    try {
      const teams = await loadTeamsJs()
      const hints = await teamsLinkHints()
      try {
        // The popup proves the Microsoft account and binds it to the signed-in
        // tret account on the server; nothing secret comes back through here.
        await teams.authentication.authenticate({
          url: `${window.location.origin}/teams/link${linkPopupQuery(hints)}`,
          width: 520,
          height: 680,
        })
      } catch (reason) {
        // Closing the popup rejects; a reason the popup reported is worth a line.
        if (typeof reason === 'string' && reason && reason !== 'CancelledByUser') {
          setError(`Could not connect: ${reason}`)
        }
        return
      }
      const result = await reestablishTeamsSession()
      if (result === 'ready') onLinked()
      else if (result === 'needs-link') {
        setError(
          'That Microsoft account is different from the one signed in to Teams. Try again and pick the same account.',
        )
      } else setError(teamsInitError() || 'Could not sign in through Microsoft Teams.')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not connect your account.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="login-wrap">
      <div className="login-card">
        <div className="sidebar-brand" style={{ padding: '0 0 6px' }}>
          <Wordmark size={26} />
        </div>
        <div className="mono-body" style={{ marginBottom: 16, lineHeight: 1.6 }}>
          To use tret in Microsoft Teams, connect your tret account once. After that, this tab signs
          you in automatically.
        </div>
        {error && (
          <div className="error-text" style={{ marginBottom: 12 }}>
            {error}
          </div>
        )}
        <button
          type="button"
          className="btn btn-primary"
          style={{ width: '100%' }}
          disabled={busy}
          onClick={() => void connect()}
        >
          {busy ? 'Connecting…' : 'Connect tret account'}
        </button>
      </div>
    </div>
  )
}
