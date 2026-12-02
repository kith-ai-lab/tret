/** Read client for the Footprint page's one bundle endpoint (`GET /api/footprint`,
 *  backend/tret/api/footprint.py). Kept out of `client.ts` on purpose. */

import { teamsFetch } from '../teams/session'

export interface FootprintRun {
  id: string
  conversation_id: string | null
  parent_run_id: string | null
  task_type: string
  status: string
  model_used: string | null
  input_tokens: number
  output_tokens: number
  cache_read_tokens: number
  cache_write_tokens: number
  /** Credits: dollars of model cost. */
  cost_usd: number
  /** With the data-centre overhead. null (never 0) when the run has no estimate. */
  energy_wh: number | null
  /** The computer's own draw, without the overhead. */
  energy_wh_compute: number | null
  co2e_g: number | null
  co2e_g_low: number | null
  co2e_g_high: number | null
  water_ml: number | null
  /** Money saved against the same-token top-model baseline (signed). */
  avoided_usd: number | null
  baseline_usd: number | null
  /** The GHG Protocol basis the carbon figure was recorded under. */
  grid_co2e_basis?: string | null
  created_at: string | null
  started_at: string | null
  finished_at: string | null
}

/** One assistant reply and what was checked on it. */
export interface FootprintCheck {
  conversation_id: string
  run_id: string | null
  ts: string | null
  model_used: string | null
  /** clean | repaired | unresolved | off | skipped | null (no record). */
  number_check: 'clean' | 'repaired' | 'unresolved' | 'off' | 'skipped' | null
  unsupported_count: number
  own_method_runs: number
  html_problem: boolean
  cut_off: boolean
}

export interface FootprintBundle {
  runs: FootprintRun[]
  checks: FootprintCheck[]
  runs_truncated: boolean
  checks_truncated: boolean
}

export async function fetchFootprint(days?: number): Promise<FootprintBundle> {
  const qs = days ? `?days=${days}` : ''
  const res = await teamsFetch(`/api/footprint${qs}`, { credentials: 'include' })
  if (!res.ok) throw new Error(`Could not load the footprint (${res.status} ${res.statusText})`)
  return (await res.json()) as FootprintBundle
}
