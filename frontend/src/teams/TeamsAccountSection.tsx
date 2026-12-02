import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { api, type ApiError, type TeamsNotifyPrefs } from '../api/client'
import { useConfirm } from '../components/shared/ConfirmDialog'
import { formatDateTime } from '../components/shared/format'

const NOTIFY_SWITCHES: { key: keyof TeamsNotifyPrefs; label: string }[] = [
  { key: 'approvals', label: 'Approval requests' },
  { key: 'batch_finished', label: 'Batch finished' },
  { key: 'run_finished', label: 'Chat run finished' },
]

/** Settings block for the person's own Microsoft Teams link. Renders only when
 *  the server has Teams turned on (`GET /api/auth/config` → `teams_enabled`). */
export function TeamsAccountSection() {
  const queryClient = useQueryClient()
  const askConfirm = useConfirm()
  const configQuery = useQuery({ queryKey: ['auth-config'], queryFn: api.authConfig, retry: false })
  const enabled = configQuery.data?.teams_enabled === true
  const linkQuery = useQuery({
    queryKey: ['teams-link'],
    queryFn: api.teamsLinkStatus,
    enabled,
    retry: false,
  })
  const botEnabled = configQuery.data?.teams_bot_enabled === true
  const notifyQuery = useQuery({
    queryKey: ['teams-notifications'],
    queryFn: api.teamsNotifications,
    enabled: enabled && botEnabled && linkQuery.data?.linked === true,
    retry: false,
  })
  const setPrefs = useMutation({
    mutationFn: api.setTeamsNotifications,
    onSuccess: (data) => queryClient.setQueryData(['teams-notifications'], data),
  })
  const unlink = useMutation({
    mutationFn: api.teamsUnlink,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['teams-link'] }),
  })

  if (!enabled || !linkQuery.data) return null
  const link = linkQuery.data
  const error = (unlink.error ?? setPrefs.error) as ApiError | null

  const disconnect = async () => {
    const ok = await askConfirm({
      title: 'Disconnect Microsoft Teams',
      message: 'The tret tab in Microsoft Teams will stop signing you in until you connect again.',
      confirmLabel: 'Disconnect',
      destructive: true,
    })
    if (ok) unlink.mutate()
  }

  return (
    <div>
      <div className="mono-label" style={{ marginBottom: 8 }}>
        Microsoft Teams
      </div>
      <div className="panel stack" style={{ gap: 10 }}>
        {link.linked ? (
          <div className="row" style={{ justifyContent: 'space-between', alignItems: 'center', gap: 12 }}>
            <div className="mono-body">
              Connected as {link.label ?? 'your Microsoft account'}
              {link.linked_at && <span className="fine-print"> · since {formatDateTime(link.linked_at)}</span>}
            </div>
            <button type="button" className="btn btn-sm" disabled={unlink.isPending} onClick={() => void disconnect()}>
              {unlink.isPending ? 'Disconnecting…' : 'Disconnect'}
            </button>
          </div>
        ) : (
          <div className="mono-body" style={{ color: 'var(--text-muted)' }}>
            Not connected. Open the tret tab in Microsoft Teams to connect.
          </div>
        )}
        {link.linked && botEnabled && notifyQuery.data && (
          <div className="stack" style={{ gap: 6 }}>
            {NOTIFY_SWITCHES.map(({ key, label }) => (
              <label key={key} className="row" style={{ gap: 8, alignItems: 'center' }}>
                <input
                  type="checkbox"
                  role="switch"
                  checked={notifyQuery.data.prefs[key]}
                  disabled={setPrefs.isPending}
                  onChange={(e) => setPrefs.mutate({ [key]: e.target.checked })}
                />
                <span className="mono-body">{label}</span>
              </label>
            ))}
            {!notifyQuery.data.installed && (
              <div className="fine-print">Add the tret app in Teams to receive notifications.</div>
            )}
          </div>
        )}
        {error && <div className="error-text">{error.message}</div>}
      </div>
    </div>
  )
}
