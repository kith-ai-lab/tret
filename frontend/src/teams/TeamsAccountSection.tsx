import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { api, type ApiError } from '../api/client'
import { useConfirm } from '../components/shared/ConfirmDialog'
import { formatDateTime } from '../components/shared/format'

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
  const unlink = useMutation({
    mutationFn: api.teamsUnlink,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['teams-link'] }),
  })

  if (!enabled || !linkQuery.data) return null
  const link = linkQuery.data
  const error = unlink.error as ApiError | null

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
        {error && <div className="error-text">{error.message}</div>}
      </div>
    </div>
  )
}
