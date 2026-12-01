/** Whole-session figures for the cohort "Session summary" panel. Pure, so
 *  `npm test` can import it. Every figure is summed over the session's
 *  assistant messages; a figure no reply recorded stays null (never 0). */
import type { ChatMessage } from '../../api/client'

/** The tools that open a member's file: the "Files read" count. */
const FILE_READ_TOOLS: ReadonlySet<string> = new Set(['read_connected_file', 'read_document'])

export interface SessionTotals {
  /** Credits (cost_usd, 1 credit = $1 of metered spend). */
  credits: number
  /** Share below a same-token top-model baseline, rounded; null when unknown or not a saving. */
  belowTopModelPct: number | null
  co2eG: number | null
  co2eLowG: number | null
  co2eHighG: number | null
  energyWh: number | null
  waterMl: number | null
  /** Replies (a continued reply counts once). */
  replies: number
  filesSaved: number
  filesRead: number
  /** Latest reply's prompt size and the model that answered it. */
  contextTokens: number | null
  contextModel: string | null
}

function sumOrNull(values: (number | null | undefined)[]): number | null {
  const present = values.filter((v): v is number => typeof v === 'number' && Number.isFinite(v))
  return present.length ? present.reduce((a, b) => a + b, 0) : null
}

export function sessionTotals(messages: readonly ChatMessage[]): SessionTotals {
  const replies = messages.filter((m) => m.role === 'assistant')
  let avoided = 0
  let baseline = 0
  for (const m of replies) {
    if (typeof m.avoided_usd === 'number' && typeof m.cost_usd === 'number') {
      avoided += m.avoided_usd
      baseline += m.cost_usd + m.avoided_usd
    }
  }
  const pct = baseline > 0 && avoided > 0 ? Math.round((avoided / baseline) * 100) : null
  const latest = [...replies].reverse().find((m) => typeof m.input_tokens === 'number')
  return {
    credits: replies.reduce((a, m) => a + (m.cost_usd ?? 0), 0),
    belowTopModelPct: pct !== null && pct >= 1 ? pct : null,
    co2eG: sumOrNull(replies.map((m) => m.co2e_g)),
    co2eLowG: sumOrNull(replies.map((m) => m.co2e_g_low)),
    co2eHighG: sumOrNull(replies.map((m) => m.co2e_g_high)),
    energyWh: sumOrNull(replies.map((m) => m.energy_wh)),
    waterMl: sumOrNull(replies.map((m) => m.energy?.water?.water_ml)),
    replies: replies.filter((m) => !m.continuation).length,
    filesSaved: replies.reduce((a, m) => a + (m.saved_files?.length ?? 0), 0),
    filesRead: replies.reduce(
      (a, m) => a + (m.activity ?? []).filter((x) => FILE_READ_TOOLS.has(x.tool)).length,
      0,
    ),
    contextTokens: latest?.input_tokens ?? null,
    contextModel: latest?.model_used ?? null,
  }
}

/** "0.80", or "<0.01" for a real but tiny spend. */
export function formatCredits(credits: number): string {
  if (credits > 0 && credits < 0.005) return '<0.01'
  return credits.toFixed(2)
}

/** "40 g", "2.4 kg": grams of CO₂e at a readable precision. */
export function formatGrams(g: number): string {
  const abs = Math.abs(g)
  if (abs >= 1000) return `${(g / 1000).toFixed(1)} kg`
  if (abs >= 10) return `${Math.round(g)} g`
  if (abs >= 1) return `${g.toFixed(1)} g`
  return `${g.toFixed(2)} g`
}

/** Share of the context window used, 0..1 (clamped); null when either is unknown. */
export function contextFraction(tokens: number | null, window: number | null | undefined): number | null {
  if (tokens === null || !window || window <= 0) return null
  return Math.min(1, Math.max(0, tokens / window))
}
