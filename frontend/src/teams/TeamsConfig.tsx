import { useEffect, useState } from 'react'

import { Wordmark } from '../components/shared/Wordmark'
import { initializeTeamsJs } from './bootstrap'

/** `/teams/config`: the channel-tab configuration page, framed inside Teams.
 *  Makes no API calls and needs no tret session: it only tells Teams where the
 *  tab should point. */
export function TeamsConfig() {
  const [problem, setProblem] = useState(false)

  useEffect(() => {
    let cancelled = false
    void (async () => {
      try {
        const teams = await initializeTeamsJs()
        if (cancelled) return
        const origin = window.location.origin
        teams.pages.config.registerOnSaveHandler((saveEvent) => {
          void teams.pages.config
            .setConfig({
              entityId: 'tret',
              contentUrl: `${origin}/?inTeams=1`,
              websiteUrl: `${origin}/`,
              suggestedDisplayName: 'tret',
            })
            .then(() => saveEvent.notifySuccess())
            .catch((err: unknown) => saveEvent.notifyFailure(err instanceof Error ? err.message : 'Could not save'))
        })
        teams.pages.config.setValidityState(true)
      } catch {
        if (!cancelled) setProblem(true)
      }
    })()
    return () => {
      cancelled = true
    }
  }, [])

  return (
    <div className="login-wrap">
      <div className="login-card">
        <div className="sidebar-brand" style={{ padding: '0 0 6px' }}>
          <Wordmark size={26} />
        </div>
        <div className="mono-body" style={{ lineHeight: 1.6 }}>
          {problem
            ? 'Open this from the tab setup in Microsoft Teams.'
            : 'Press Save to add tret to this channel. Everyone in the channel signs in with their own account.'}
        </div>
      </div>
    </div>
  )
}
