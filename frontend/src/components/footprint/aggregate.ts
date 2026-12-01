/** Pure aggregation for the Footprint page. No React, no fetching, so it is
 *  tested directly (tests/footprint.test.ts). Rule held throughout: a figure the
 *  data does not have is `null`, never 0 — "no estimate" and "emitted nothing"
 *  are different claims. */
import type { FootprintCheck, FootprintRun } from '../../api/footprint'

export type Period = 'all' | '7' | '30'

export interface Filters {
  period: Period
  /** 'all', 'none' (ungrouped) or a group id. */
  group: string
  /** 'all' or a model id. */
  model: string
}

export const DEFAULT_FILTERS: Filters = { period: 'all', group: 'all', model: 'all' }

/** conversation id -> group id (null = ungrouped). */
export type GroupOf = ReadonlyMap<string, string | null>

export function periodDays(period: Period): number | undefined {
  return period === 'all' ? undefined : Number(period)
}

function inPeriod(iso: string | null, period: Period, now: number): boolean {
  if (period === 'all') return true
  if (!iso) return false
  const t = Date.parse(iso)
  return Number.isFinite(t) && t >= now - Number(period) * 86_400_000
}

function inGroup(conversationId: string | null, group: string, groupOf: GroupOf): boolean {
  if (group === 'all') return true
  const g = conversationId ? (groupOf.get(conversationId) ?? null) : null
  return group === 'none' ? g === null : g === group
}

export function filterRuns(
  runs: FootprintRun[],
  f: Filters,
  groupOf: GroupOf,
  now: number = Date.now(),
): FootprintRun[] {
  return runs.filter(
    (r) =>
      inPeriod(r.created_at, f.period, now) &&
      inGroup(r.conversation_id, f.group, groupOf) &&
      (f.model === 'all' || r.model_used === f.model),
  )
}

export function filterChecks(
  checks: FootprintCheck[],
  f: Filters,
  groupOf: GroupOf,
  now: number = Date.now(),
): FootprintCheck[] {
  return checks.filter(
    (c) =>
      inPeriod(c.ts, f.period, now) &&
      inGroup(c.conversation_id, f.group, groupOf) &&
      (f.model === 'all' || c.model_used === f.model),
  )
}

/** "anthropic/claude-sonnet-4" -> "claude-sonnet-4". */
export function shortModel(id: string | null | undefined): string {
  if (!id) return 'Unknown model'
  const i = id.lastIndexOf('/')
  return i >= 0 && i < id.length - 1 ? id.slice(i + 1) : id
}

function sumOf(values: Array<number | null>): number | null {
  let total = 0
  let any = false
  for (const v of values) {
    if (v !== null && v !== undefined) {
      total += v
      any = true
    }
  }
  return any ? total : null
}

export interface Summary {
  runs: number
  topLevelRuns: number
  helperRuns: number
  credits: number
  co2eG: number | null
  co2eLowG: number | null
  co2eHighG: number | null
  /** Runs that carry no carbon figure; counted, never summed as 0. */
  runsWithoutCo2e: number
  /** Carbon was recorded under more than one accounting basis, so adding it up
   *  would mix two different methods; the page then shows no total. */
  carbonMixedBasis: boolean
  energyWh: number | null
  energyWhCompute: number | null
  waterMl: number | null
  runsWithoutWater: number
  avoidedUsd: number | null
  baselineUsd: number | null
  /** Share of top-model spend not spent; null when no run has a baseline. */
  cheaperPct: number | null
}

export function summarize(runs: FootprintRun[]): Summary {
  const topLevel = runs.filter((r) => !r.parent_run_id).length
  const bases = new Set(runs.filter((r) => r.co2e_g !== null && r.grid_co2e_basis).map((r) => r.grid_co2e_basis))
  const mixed = bases.size > 1
  const withBaseline = runs.filter((r) => r.baseline_usd !== null && r.avoided_usd !== null)
  const baselineUsd = sumOf(withBaseline.map((r) => r.baseline_usd))
  const avoidedUsd = sumOf(withBaseline.map((r) => r.avoided_usd))
  return {
    runs: runs.length,
    topLevelRuns: topLevel,
    helperRuns: runs.length - topLevel,
    credits: runs.reduce((a, r) => a + (r.cost_usd || 0), 0),
    co2eG: mixed ? null : sumOf(runs.map((r) => r.co2e_g)),
    co2eLowG: mixed ? null : sumOf(runs.map((r) => r.co2e_g_low ?? r.co2e_g)),
    co2eHighG: mixed ? null : sumOf(runs.map((r) => r.co2e_g_high ?? r.co2e_g)),
    runsWithoutCo2e: runs.filter((r) => r.co2e_g === null).length,
    carbonMixedBasis: mixed,
    energyWh: sumOf(runs.map((r) => r.energy_wh)),
    energyWhCompute: sumOf(runs.map((r) => r.energy_wh_compute)),
    waterMl: sumOf(runs.map((r) => r.water_ml)),
    runsWithoutWater: runs.filter((r) => r.water_ml === null).length,
    avoidedUsd,
    baselineUsd,
    cheaperPct: baselineUsd && avoidedUsd !== null ? (avoidedUsd / baselineUsd) * 100 : null,
  }
}

export interface Group {
  key: string
  label: string
  runs: FootprintRun[]
  summary: Summary
}

function groupRuns(runs: FootprintRun[], keyOf: (r: FootprintRun) => string, labelOf: (key: string) => string): Group[] {
  const map = new Map<string, FootprintRun[]>()
  for (const r of runs) {
    const k = keyOf(r)
    const list = map.get(k)
    if (list) list.push(r)
    else map.set(k, [r])
  }
  return [...map.entries()].map(([key, list]) => ({ key, label: labelOf(key), runs: list, summary: summarize(list) }))
}

export const NO_SESSION_KEY = '__none'

export function bySession(runs: FootprintRun[], titles: ReadonlyMap<string, string>): Group[] {
  return groupRuns(
    runs,
    (r) => r.conversation_id ?? NO_SESSION_KEY,
    (k) => (k === NO_SESSION_KEY ? 'Not in a session' : (titles.get(k) ?? 'Untitled session')),
  )
}

export function byModel(runs: FootprintRun[]): Group[] {
  return groupRuns(
    runs,
    (r) => r.model_used ?? '',
    (k) => shortModel(k || null),
  )
}

export function lastRunAt(runs: FootprintRun[]): string | null {
  let best: string | null = null
  for (const r of runs) if (r.created_at && (best === null || r.created_at > best)) best = r.created_at
  return best
}

export interface DayBar {
  date: string
  total: number
  /** model id -> grams, for the stacked view. */
  parts: Record<string, number>
}

/** Carbon per calendar day (local date), oldest first. Runs with no carbon
 *  figure are left out of the bars, not drawn as zero. */
export function carbonByDay(runs: FootprintRun[]): DayBar[] {
  const days = new Map<string, DayBar>()
  for (const r of runs) {
    if (r.co2e_g === null || !r.created_at) continue
    const d = new Date(r.created_at)
    if (Number.isNaN(d.getTime())) continue
    const key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
    const bar = days.get(key) ?? { date: key, total: 0, parts: {} }
    bar.total += r.co2e_g
    const m = r.model_used ?? ''
    bar.parts[m] = (bar.parts[m] ?? 0) + r.co2e_g
    days.set(key, bar)
  }
  return [...days.values()].sort((a, b) => a.date.localeCompare(b.date))
}

export interface CheckCounts {
  replies: number
  checked: number
  tracedFirstTime: number
  fixedAfterRewrite: number
  needSource: number
  notChecked: number
  ownMethodCalculations: number
  pagesWithProblems: number
  cutOff: number
}

export function countChecks(checks: FootprintCheck[]): CheckCounts {
  const c: CheckCounts = {
    replies: checks.length,
    checked: 0,
    tracedFirstTime: 0,
    fixedAfterRewrite: 0,
    needSource: 0,
    notChecked: 0,
    ownMethodCalculations: 0,
    pagesWithProblems: 0,
    cutOff: 0,
  }
  for (const k of checks) {
    if (k.number_check === 'clean') c.tracedFirstTime++
    else if (k.number_check === 'repaired') c.fixedAfterRewrite++
    else if (k.number_check === 'unresolved') c.needSource++
    else c.notChecked++
    c.ownMethodCalculations += k.own_method_runs
    if (k.html_problem) c.pagesWithProblems++
    if (k.cut_off) c.cutOff++
  }
  c.checked = c.tracedFirstTime + c.fixedAfterRewrite + c.needSource
  return c
}

export function durationSeconds(r: FootprintRun): number | null {
  if (!r.started_at || !r.finished_at) return null
  const ms = Date.parse(r.finished_at) - Date.parse(r.started_at)
  return Number.isFinite(ms) && ms >= 0 ? ms / 1000 : null
}

function csvCell(value: string | number | null): string {
  if (value === null) return ''
  const s = String(value)
  return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
}

export const CSV_HEADER = [
  'when',
  'session',
  'run_type',
  'status',
  'model',
  'context_in_tokens',
  'out_tokens',
  'credits_usd',
  'energy_wh',
  'co2e_g',
  'co2e_low_g',
  'co2e_high_g',
  'water_ml',
  'duration_s',
  'run_id',
]

/** The runs table as CSV, one row per run in the order given. Missing figures
 *  are empty cells, never 0. */
export function runsToCsv(runs: FootprintRun[], titles: ReadonlyMap<string, string>): string {
  const lines = [CSV_HEADER.join(',')]
  for (const r of runs) {
    const session = r.conversation_id ? (titles.get(r.conversation_id) ?? 'Untitled session') : ''
    lines.push(
      [
        r.created_at,
        session,
        r.parent_run_id ? 'helper' : 'top-level',
        r.status,
        r.model_used,
        r.input_tokens + r.cache_read_tokens + r.cache_write_tokens,
        r.output_tokens,
        r.cost_usd,
        r.energy_wh,
        r.co2e_g,
        r.co2e_g_low,
        r.co2e_g_high,
        r.water_ml,
        durationSeconds(r),
        r.id,
      ]
        .map(csvCell)
        .join(','),
    )
  }
  return `${lines.join('\n')}\n`
}

export type SortDir = 'asc' | 'desc'

/** Stable sort by a numeric/string key; nulls always sort last. */
export function sortBy<T>(rows: T[], key: (row: T) => number | string | null, dir: SortDir): T[] {
  const sign = dir === 'asc' ? 1 : -1
  return rows
    .map((row, i) => ({ row, i, k: key(row) }))
    .sort((a, b) => {
      if (a.k === null && b.k === null) return a.i - b.i
      if (a.k === null) return 1
      if (b.k === null) return -1
      const cmp = typeof a.k === 'string' && typeof b.k === 'string' ? a.k.localeCompare(b.k) : (a.k as number) - (b.k as number)
      return cmp === 0 ? a.i - b.i : sign * cmp
    })
    .map((x) => x.row)
}
