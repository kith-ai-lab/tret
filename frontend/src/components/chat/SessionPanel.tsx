import { useQuery } from '@tanstack/react-query'
import { useMemo } from 'react'

import { api, type ChatMessage, type ModelInfo } from '../../api/client'
import { contextFraction, formatCredits, formatGrams, sessionTotals } from './sessionTotals'
import './session-panel.css'

const NOT_RECORDED = 'Not recorded'

function formatTokens(n: number): string {
  return n >= 1000 ? `${(n / 1000).toFixed(n >= 100_000 ? 0 : 1)}k` : String(n)
}

function formatWater(ml: number): string {
  return ml >= 1000 ? `${(ml / 1000).toFixed(2)} L` : `${ml < 10 ? ml.toFixed(1) : Math.round(ml)} mL`
}

function formatEnergy(wh: number): string {
  return wh >= 1000 ? `${(wh / 1000).toFixed(2)} kWh` : `${wh < 10 ? wh.toFixed(2) : wh.toFixed(1)} Wh`
}

/** Right-hand "Session summary" (cohort chat): whole-session figures summed from
 *  the conversation's assistant messages. The line under each reply is that
 *  reply; this is the lot. */
export function SessionPanel({
  messages,
  models,
  onClose,
}: {
  messages: ChatMessage[]
  models: ModelInfo[]
  onClose: () => void
}) {
  const t = useMemo(() => sessionTotals(messages), [messages])
  // Same query as Settings > Billing, so this is usually a cache read. Absent
  // billing (open core, or an error) simply omits the "left" figure.
  const billing = useQuery({ queryKey: ['billing-status'], queryFn: api.billingStatus, retry: false })
  const balance = billing.data?.enabled ? billing.data.balance_usd : null

  const windowTokens = models.find((m) => m.id === t.contextModel)?.context_window ?? null
  const ctx = contextFraction(t.contextTokens, windowTokens)

  return (
    <aside className="session-panel" aria-label="Session summary">
      <div className="session-panel-head">
        <h2>Session summary</h2>
        <button type="button" className="icon-btn" onClick={onClose} aria-label="Close session summary">
          ✕
        </button>
      </div>

      <dl className="session-panel-list">
        <div>
          <dt>Credits used</dt>
          <dd>
            {formatCredits(t.credits)}
            {balance !== null && <span className="session-panel-sub"> of {formatCredits(balance)} left</span>}
          </dd>
          {t.belowTopModelPct !== null && (
            <div className="session-panel-note">about {t.belowTopModelPct}% below a top model</div>
          )}
        </div>
        <div>
          <dt>Emissions</dt>
          <dd>{t.co2eG === null ? NOT_RECORDED : formatGrams(t.co2eG) + ' CO₂e'}</dd>
          <div className="session-panel-note">
            {t.co2eG === null
              ? 'No estimate for this session yet.'
              : `Estimate, with a range${
                  t.co2eLowG !== null && t.co2eHighG !== null
                    ? ` (${formatGrams(t.co2eLowG)} – ${formatGrams(t.co2eHighG)})`
                    : ''
                }`}
          </div>
        </div>
        <div>
          <dt>Energy</dt>
          <dd>{t.energyWh === null ? NOT_RECORDED : formatEnergy(t.energyWh)}</dd>
        </div>
        {t.waterMl !== null && (
          <div>
            <dt>Water</dt>
            <dd>{formatWater(t.waterMl)}</dd>
          </div>
        )}
        <div>
          <dt>Context used</dt>
          <dd>
            {t.contextTokens === null
              ? NOT_RECORDED
              : ctx === null
                ? `${formatTokens(t.contextTokens)} tokens`
                : `${formatTokens(t.contextTokens)} of ${formatTokens(windowTokens ?? 0)}`}
          </dd>
          {ctx !== null && (
            <div
              className="session-panel-bar"
              role="progressbar"
              aria-label="Context used"
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={Math.round(ctx * 100)}
            >
              <span style={{ width: `${Math.max(2, Math.round(ctx * 100))}%` }} />
            </div>
          )}
          <div className="session-panel-note">When this fills, Tret summarises older messages.</div>
        </div>
        <div>
          <dt>Replies</dt>
          <dd>{t.replies}</dd>
        </div>
        <div>
          <dt>Files saved</dt>
          <dd>{t.filesSaved}</dd>
        </div>
        <div>
          <dt>Files read</dt>
          <dd>{t.filesRead}</dd>
        </div>
      </dl>

      <p className="session-panel-foot">
        The line under each reply shows that reply. This panel shows the whole session.
      </p>
    </aside>
  )
}
