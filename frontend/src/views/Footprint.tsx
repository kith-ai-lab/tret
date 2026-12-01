/** Footprint (Tret Learning / cohort edition): one page that replaces Runs,
 *  Analytics and Emissions in the cohort nav. Credits, energy, carbon and water
 *  by session, run and model, plus what Tret checked on its replies.
 *
 *  Same rule as the Emissions page: no number appears that the data did not
 *  send. Totals are sums of what runs recorded; a run with no estimate is
 *  counted as "no estimate", never as zero. */
import { useQuery } from '@tanstack/react-query'
import { Fragment, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'

import { api, sessionApi } from '../api/client'
import { fetchFootprint, type FootprintRun } from '../api/footprint'
import {
  type Filters,
  DEFAULT_FILTERS,
  type Period,
  type SortDir,
  bySession,
  byModel,
  carbonByDay,
  countChecks,
  durationSeconds,
  filterChecks,
  filterRuns,
  lastRunAt,
  periodDays,
  runsToCsv,
  shortModel,
  sortBy,
  summarize,
} from '../components/footprint/aggregate'
import { DayChart, HBars } from '../components/footprint/Charts'
import { HowWorkedOut } from '../components/footprint/HowWorkedOut'
import '../components/footprint/footprint.css'
import { formatCredits } from '../components/chat/sessionTotals'
import {
  NO_ESTIMATE,
  NO_WATER,
  formatCo2eScaled,
  formatCo2eWithBand,
  formatCostScaled,
  formatDateTime,
  formatEnergyScaled,
  formatTokens,
  formatWaterScaled,
} from '../components/shared/format'
import { QueryError } from '../components/shared/MonoTable'

const TABS = ['Overview', 'Sessions', 'Runs', 'Models', 'Checks', 'How this is worked out'] as const
type Tab = (typeof TABS)[number]

const PERIODS: Array<{ value: Period; label: string }> = [
  { value: 'all', label: 'All time' },
  { value: '7', label: 'Last 7 days' },
  { value: '30', label: 'Last 30 days' },
]

const RUNS_PAGE = 100

/** What each check means, in plain words. */
const CHECK_ROWS: Array<{ key: string; name: string; meaning: string }> = [
  { key: 'replies', name: 'Replies', meaning: 'Replies Tret wrote in the sessions and period shown.' },
  {
    key: 'checked',
    name: 'Numbers checked',
    meaning: 'Replies where Tret compared the numbers against your files and its own calculations.',
  },
  {
    key: 'tracedFirstTime',
    name: 'Traced first time',
    meaning: 'Every number in the reply matched a file you gave Tret or a calculation it ran.',
  },
  {
    key: 'fixedAfterRewrite',
    name: 'Fixed after a rewrite',
    meaning: 'Some numbers could not be traced at first, so Tret rewrote the reply, and the rewrite passed.',
  },
  {
    key: 'needSource',
    name: 'Still need a source',
    meaning: 'Some numbers could not be traced even after a rewrite. Check them before you share.',
  },
  {
    key: 'notChecked',
    name: 'Not checked',
    meaning:
      'The check did not apply: nothing was retrieved to compare against, the check was switched off, or the reply is older than the check.',
  },
  {
    key: 'ownMethodCalculations',
    name: 'Own-method calculations',
    meaning: 'Tret did the arithmetic itself. The inputs and the code are saved with the file.',
  },
  {
    key: 'pagesWithProblems',
    name: 'Pages with problems',
    meaning: 'A web page or file Tret made had formatting problems that were not repaired.',
  },
  {
    key: 'cutOff',
    name: 'Cut off at the limit',
    meaning: 'A reply was too long and stopped part-way. Use Continue to get the rest.',
  },
]

export function Footprint() {
  const [tab, setTab] = useState<Tab>('Overview')
  const [filters, setFilters] = useState<Filters>(DEFAULT_FILTERS)

  const days = periodDays(filters.period)
  const bundle = useQuery({ queryKey: ['footprint', days ?? 'all'], queryFn: () => fetchFootprint(days) })
  const sessions = useQuery({ queryKey: ['footprint-sessions'], queryFn: api.listConversations })
  const archived = useQuery({ queryKey: ['footprint-sessions-archived'], queryFn: sessionApi.listArchivedConversations })
  const groups = useQuery({ queryKey: ['footprint-groups'], queryFn: sessionApi.listGroups })

  const titles = useMemo(() => {
    const m = new Map<string, string>()
    for (const c of [...(archived.data ?? []), ...(sessions.data ?? [])]) m.set(c.id, c.title || 'Untitled session')
    return m
  }, [sessions.data, archived.data])

  const groupOf = useMemo(() => {
    const m = new Map<string, string | null>()
    for (const c of [...(archived.data ?? []), ...(sessions.data ?? [])]) m.set(c.id, c.group_id ?? null)
    return m
  }, [sessions.data, archived.data])

  const groupTitles = useMemo(() => new Map((groups.data ?? []).map((g) => [g.id, g.title])), [groups.data])

  const allRuns = bundle.data?.runs
  const modelOptions = useMemo(
    () => [...new Set((allRuns ?? []).map((r) => r.model_used).filter((m): m is string => !!m))].sort(),
    [allRuns],
  )

  const runs = useMemo(() => filterRuns(allRuns ?? [], filters, groupOf), [allRuns, filters, groupOf])
  const checks = useMemo(() => filterChecks(bundle.data?.checks ?? [], filters, groupOf), [bundle.data, filters, groupOf])
  const summary = useMemo(() => summarize(runs), [runs])

  const set = (patch: Partial<Filters>) => setFilters((f) => ({ ...f, ...patch }))

  function exportCsv() {
    const blob = new Blob([runsToCsv(runs, titles)], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = 'footprint-runs.csv'
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(url)
  }

  return (
    <div className="stack" style={{ gap: 20 }}>
      <div>
        <h1 className="view-title">Footprint</h1>
        <div className="view-sub">
          What your work with Tret has used, and what Tret checked on the way: credits, energy, carbon and water, with
          every session and run behind them.
        </div>
      </div>

      <div className="fp-filters">
        <select
          value={filters.period}
          onChange={(e) => set({ period: e.target.value as Period })}
          aria-label="Period"
        >
          {PERIODS.map((p) => (
            <option key={p.value} value={p.value}>
              {p.label}
            </option>
          ))}
        </select>
        <select value={filters.group} onChange={(e) => set({ group: e.target.value })} aria-label="Session group">
          <option value="all">All groups</option>
          {(groups.data ?? []).map((g) => (
            <option key={g.id} value={g.id}>
              {g.title}
            </option>
          ))}
          <option value="none">Ungrouped</option>
        </select>
        <select value={filters.model} onChange={(e) => set({ model: e.target.value })} aria-label="Model">
          <option value="all">All models</option>
          {modelOptions.map((m) => (
            <option key={m} value={m}>
              {shortModel(m)}
            </option>
          ))}
        </select>
        <button type="button" className="btn" onClick={exportCsv} disabled={runs.length === 0}>
          Export CSV
        </button>
      </div>

      <div className="tabs" role="tablist" aria-label="Footprint sections">
        {TABS.map((t) => (
          <button
            key={t}
            type="button"
            role="tab"
            id={`fp-tab-${t}`}
            aria-selected={tab === t}
            aria-controls="fp-panel"
            className={`tab${tab === t ? ' active' : ''}`}
            onClick={() => setTab(t)}
          >
            {t}
          </button>
        ))}
      </div>

      <div id="fp-panel" role="tabpanel" aria-labelledby={`fp-tab-${tab}`}>
        {tab === 'How this is worked out' ? (
          <HowWorkedOut topModel={topModelOf(runs)} />
        ) : bundle.isLoading ? (
          <div className="empty pulse">Loading your footprint…</div>
        ) : bundle.isError ? (
          <QueryError error={bundle.error} />
        ) : (
          <>
            {(bundle.data?.runs_truncated || bundle.data?.checks_truncated) && (
              <div className="fp-note" style={{ marginBottom: 10 }}>
                This is the most recent part of a long history. Choose a shorter period for the full picture.
              </div>
            )}
            {tab === 'Overview' && (
              <Overview runs={runs} checks={checks} summary={summary} titles={titles} filters={filters} />
            )}
            {tab === 'Sessions' && <SessionsTab runs={runs} titles={titles} groupOf={groupOf} groupTitles={groupTitles} />}
            {tab === 'Runs' && <RunsTab runs={runs} titles={titles} />}
            {tab === 'Models' && <ModelsTab runs={runs} />}
            {tab === 'Checks' && <ChecksTab checks={checks} />}
          </>
        )}
      </div>
    </div>
  )
}

function topModelOf(runs: FootprintRun[]): string | null {
  const groups = byModel(runs).filter((g) => g.key)
  groups.sort((a, b) => b.runs.length - a.runs.length)
  return groups[0]?.key ?? null
}

function Tile({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return (
    <div className="fp-tile">
      <div className="mono-label">{label}</div>
      <div className="fp-tile-value">{value}</div>
      {sub && <div className="fp-tile-sub">{sub}</div>}
    </div>
  )
}

function plural(n: number, one: string, many = `${one}s`): string {
  return `${n.toLocaleString('en-US')} ${n === 1 ? one : many}`
}

function Overview({
  runs,
  checks,
  summary: s,
  titles,
  filters,
}: {
  runs: FootprintRun[]
  checks: ReturnType<typeof filterChecks>
  summary: ReturnType<typeof summarize>
  titles: ReadonlyMap<string, string>
  filters: Filters
}) {
  const [byModelView, setByModelView] = useState(false)
  const bars = useMemo(() => carbonByDay(runs), [runs])
  const modelsByCarbon = useMemo(
    () =>
      byModel(runs)
        .map((g) => ({ key: g.key, g: g.summary.co2eG ?? 0 }))
        .filter((m) => m.key && m.g > 0)
        .sort((a, b) => b.g - a.g)
        .slice(0, 5)
        .map((m) => m.key),
    [runs],
  )
  const counts = useMemo(() => countChecks(checks), [checks])
  const topSessions = useMemo(
    () =>
      bySession(runs, titles)
        .filter((g) => g.summary.credits > 0)
        .sort((a, b) => b.summary.credits - a.summary.credits)
        .slice(0, 8),
    [runs, titles],
  )

  if (runs.length === 0) {
    return (
      <div className="empty">
        {filters.period === 'all' && filters.group === 'all' && filters.model === 'all'
          ? 'No runs yet. Start a session and its footprint shows up here.'
          : 'No runs match these filters.'}
      </div>
    )
  }

  const co2e =
    s.co2eG === null
      ? s.carbonMixedBasis
        ? 'Not added up'
        : NO_ESTIMATE
      : formatCo2eWithBand(s.co2eG, s.co2eLowG, s.co2eHighG).replace(/ \(.*\)$/, '')
  const co2eRange =
    s.co2eG !== null && s.co2eLowG !== null && s.co2eHighG !== null
      ? `Range ${formatCo2eWithBand(s.co2eG, s.co2eLowG, s.co2eHighG).match(/\((.*)\)$/)?.[1] ?? ''}`
      : s.carbonMixedBasis
        ? 'Runs were recorded under different accounting methods, so a single total would mislead'
        : undefined

  return (
    <div className="stack" style={{ gap: 24 }}>
      <div className="fp-tiles">
        <Tile label="Credits used" value={formatCredits(s.credits)} sub={plural(s.topLevelRuns, 'top-level run')} />
        <Tile
          label="CO₂e estimate"
          value={co2e}
          sub={[co2eRange, s.runsWithoutCo2e > 0 ? `${plural(s.runsWithoutCo2e, 'run')} with no estimate` : null]
            .filter(Boolean)
            .join(' · ')}
        />
        <Tile
          label="Energy"
          value={formatEnergyScaled(s.energyWh) ?? NO_ESTIMATE}
          sub={
            s.energyWhCompute !== null
              ? `with data-centre overhead · ${formatEnergyScaled(s.energyWhCompute)} without`
              : 'with data-centre overhead'
          }
        />
        <Tile
          label="Water"
          value={formatWaterScaled(s.waterMl) ?? NO_WATER}
          sub={
            s.waterMl !== null && s.runsWithoutWater > 0
              ? `${plural(s.runsWithoutWater, 'run')} with no water figure`
              : s.waterMl === null
                ? 'Not recorded for these runs'
                : 'Estimated, water used up'
          }
        />
        <Tile
          label="Cheaper than a top model"
          value={s.cheaperPct === null ? NO_ESTIMATE : `${s.cheaperPct.toFixed(1)}%`}
          sub={
            s.avoidedUsd === null
              ? 'No top-model comparison recorded'
              : `${formatCostScaled(s.avoidedUsd)} not spent · an efficiency indicator, not an offset`
          }
        />
        <Tile
          label="Runs"
          value={s.runs.toLocaleString('en-US')}
          sub={`${plural(s.topLevelRuns, 'top-level run')} + ${plural(s.helperRuns, 'helper run')}`}
        />
      </div>

      <section>
        <div className="row" style={{ justifyContent: 'space-between', alignItems: 'center' }}>
          <h2 className="mono-label fp-section-title">Carbon per day</h2>
          <label className="mono-label">
            <input type="checkbox" checked={byModelView} onChange={(e) => setByModelView(e.target.checked)} /> By model
          </label>
        </div>
        {bars.length === 0 ? (
          <div className="empty">No carbon estimates in these runs.</div>
        ) : (
          <DayChart
            bars={bars}
            stacked={byModelView}
            models={modelsByCarbon}
            format={(g) => formatCo2eScaled(g) ?? NO_ESTIMATE}
          />
        )}
      </section>

      <section>
        <h2 className="mono-label fp-section-title">Checks on Tret&rsquo;s replies</h2>
        {counts.replies === 0 ? (
          <div className="empty">No replies in these filters.</div>
        ) : (
          <div className="fp-check-grid">
            <Tile label="Replies checked" value={`${counts.checked} of ${counts.replies}`} />
            <Tile label="Numbers all traced first time" value={String(counts.tracedFirstTime)} />
            <Tile label="Fixed after a rewrite" value={String(counts.fixedAfterRewrite)} />
            <Tile label="Still need a source" value={String(counts.needSource)} />
            <Tile label="Not checked" value={String(counts.notChecked)} />
            <Tile label="Own-method calculations" value={String(counts.ownMethodCalculations)} />
            <Tile label="Pages with problems" value={String(counts.pagesWithProblems)} />
            <Tile label="Cut off at the limit" value={String(counts.cutOff)} />
          </div>
        )}
      </section>

      <section>
        <h2 className="mono-label fp-section-title">Most credits used</h2>
        {topSessions.length === 0 ? (
          <div className="empty">No spend yet.</div>
        ) : (
          <HBars
            label="Credits used by session, largest first"
            rows={topSessions.map((g) => ({
              key: g.key,
              label: g.label,
              value: g.summary.credits,
              text: formatCredits(g.summary.credits),
            }))}
          />
        )}
      </section>
    </div>
  )
}

function SortHeader({
  label,
  active,
  dir,
  onClick,
  align,
}: {
  label: string
  active: boolean
  dir: SortDir
  onClick: () => void
  align?: 'num'
}) {
  return (
    <th className={align} aria-sort={active ? (dir === 'asc' ? 'ascending' : 'descending') : 'none'}>
      <button type="button" className="fp-sort" onClick={onClick}>
        {label}
        {active ? (dir === 'asc' ? ' ▲' : ' ▼') : ''}
      </button>
    </th>
  )
}

type SessionSort = 'title' | 'group' | 'runs' | 'credits' | 'co2e' | 'models' | 'last'

function SessionsTab({
  runs,
  titles,
  groupOf,
  groupTitles,
}: {
  runs: FootprintRun[]
  titles: ReadonlyMap<string, string>
  groupOf: ReadonlyMap<string, string | null>
  groupTitles: ReadonlyMap<string, string>
}) {
  const [sort, setSort] = useState<{ key: SessionSort; dir: SortDir }>({ key: 'credits', dir: 'desc' })
  const rows = useMemo(() => {
    const base = bySession(runs, titles).map((g) => {
      const gid = groupOf.get(g.key) ?? null
      return {
        ...g,
        group: gid ? (groupTitles.get(gid) ?? 'Group') : 'Ungrouped',
        models: [...new Set(g.runs.map((r) => shortModel(r.model_used)))].sort(),
        last: lastRunAt(g.runs),
      }
    })
    const keyOf: Record<SessionSort, (r: (typeof base)[number]) => number | string | null> = {
      title: (r) => r.label.toLowerCase(),
      group: (r) => r.group.toLowerCase(),
      runs: (r) => r.runs.length,
      credits: (r) => r.summary.credits,
      co2e: (r) => r.summary.co2eG,
      models: (r) => r.models.length,
      last: (r) => r.last,
    }
    return sortBy(base, keyOf[sort.key], sort.dir)
  }, [runs, titles, groupOf, groupTitles, sort])

  const head = (key: SessionSort, label: string, align?: 'num') => (
    <SortHeader
      label={label}
      align={align}
      active={sort.key === key}
      dir={sort.dir}
      onClick={() =>
        setSort((s) => ({ key, dir: s.key === key && s.dir === 'desc' ? 'asc' : 'desc' }))
      }
    />
  )

  if (rows.length === 0) return <div className="empty">No sessions match these filters.</div>
  return (
    <table className="mono-table">
      <thead>
        <tr>
          {head('title', 'Session')}
          {head('group', 'Group')}
          {head('runs', 'Runs', 'num')}
          {head('credits', 'Credits', 'num')}
          {head('co2e', 'CO₂e', 'num')}
          {head('models', 'Models')}
          {head('last', 'Last run')}
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.key}>
            <td>
              {r.key === '__none' ? (
                r.label
              ) : (
                <Link to={`/?session=${r.key}`} title="Open this session">
                  {r.label}
                </Link>
              )}
            </td>
            <td>{r.group}</td>
            <td className="num">{r.runs.length.toLocaleString('en-US')}</td>
            <td className="num">{formatCredits(r.summary.credits)}</td>
            <td className="num">{formatCo2eScaled(r.summary.co2eG) ?? NO_ESTIMATE}</td>
            <td>{r.models.join(', ')}</td>
            <td>{r.last ? formatDateTime(r.last) : '—'}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

function plainRunSummary(r: FootprintRun, title: string | null): string {
  const secs = durationSeconds(r)
  const parts = [
    `${r.parent_run_id ? 'A helper run' : 'A run'}${title ? ` in “${title}”` : ''} on ${shortModel(r.model_used)}`,
    r.status === 'completed' ? 'finished' : r.status.replace(/_/g, ' '),
    secs !== null ? `in ${secs < 10 ? secs.toFixed(1) : Math.round(secs)} s` : null,
  ].filter(Boolean)
  const tokens = `It read ${formatTokens(r.input_tokens + r.cache_read_tokens + r.cache_write_tokens)} tokens and wrote ${formatTokens(r.output_tokens)}, using ${formatCredits(r.cost_usd)} credits`
  const footprint =
    r.co2e_g === null
      ? 'No carbon estimate was recorded for it.'
      : `Its estimated footprint is ${formatCo2eWithBand(r.co2e_g, r.co2e_g_low, r.co2e_g_high)}${r.energy_wh !== null ? ` from ${formatEnergyScaled(r.energy_wh)}` : ''}.`
  return `${parts.join(' ')}. ${tokens}. ${footprint}`
}

function RunsTab({ runs, titles }: { runs: FootprintRun[]; titles: ReadonlyMap<string, string> }) {
  const [shown, setShown] = useState(RUNS_PAGE)
  const [open, setOpen] = useState<string | null>(null)
  const rows = runs.slice(0, shown)
  if (runs.length === 0) return <div className="empty">No runs match these filters.</div>
  return (
    <div className="stack" style={{ gap: 10 }}>
      <table className="mono-table">
        <thead>
          <tr>
            <th>When</th>
            <th>Session</th>
            <th>Model</th>
            <th className="num">Context in / out</th>
            <th className="num">Credits</th>
            <th className="num">Energy</th>
            <th className="num">CO₂e</th>
            <th className="num">Duration</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => {
            const title = r.conversation_id ? (titles.get(r.conversation_id) ?? 'Untitled session') : null
            const expanded = open === r.id
            const secs = durationSeconds(r)
            return (
              <Fragment key={r.id}>
                <tr
                  className="clickable"
                  role="button"
                  tabIndex={0}
                  aria-expanded={expanded}
                  aria-label={`Run on ${shortModel(r.model_used)}${title ? ` in ${title}` : ''}. Show details`}
                  onClick={() => setOpen(expanded ? null : r.id)}
                  onKeyDown={(e) => {
                    if (e.target !== e.currentTarget || (e.key !== 'Enter' && e.key !== ' ')) return
                    e.preventDefault()
                    setOpen(expanded ? null : r.id)
                  }}
                >
                  <td>{r.created_at ? formatDateTime(r.created_at) : '—'}</td>
                  <td>{title ?? '—'}</td>
                  <td>
                    {shortModel(r.model_used)}
                    {r.parent_run_id && <span className="chip" style={{ marginLeft: 6 }}>helper</span>}
                  </td>
                  <td className="num">
                    {formatTokens(r.input_tokens + r.cache_read_tokens + r.cache_write_tokens)} / {formatTokens(r.output_tokens)}
                  </td>
                  <td className="num">{formatCredits(r.cost_usd)}</td>
                  <td className="num">{formatEnergyScaled(r.energy_wh) ?? NO_ESTIMATE}</td>
                  <td className="num">{formatCo2eScaled(r.co2e_g) ?? NO_ESTIMATE}</td>
                  <td className="num">{secs === null ? '—' : `${secs < 10 ? secs.toFixed(1) : Math.round(secs)} s`}</td>
                </tr>
                {expanded && (
                  <tr>
                    <td colSpan={8} className="fp-detail">
                      {plainRunSummary(r, title)} <Link to={`/runs/${r.id}`}>Open the run page</Link>
                    </td>
                  </tr>
                )}
              </Fragment>
            )
          })}
        </tbody>
      </table>
      {runs.length > shown && (
        <div>
          <button type="button" className="btn" onClick={() => setShown((n) => n + RUNS_PAGE)}>
            Show more ({(runs.length - shown).toLocaleString('en-US')} left)
          </button>
        </div>
      )}
    </div>
  )
}

function ModelsTab({ runs }: { runs: FootprintRun[] }) {
  const rows = useMemo(() => byModel(runs).sort((a, b) => b.summary.credits - a.summary.credits), [runs])
  if (rows.length === 0) return <div className="empty">No runs match these filters.</div>
  const withCarbon = rows.filter((g) => (g.summary.co2eG ?? 0) > 0).sort((a, b) => (b.summary.co2eG ?? 0) - (a.summary.co2eG ?? 0))
  return (
    <div className="stack" style={{ gap: 24 }}>
      <div className="fp-cols">
        <section>
          <h2 className="mono-label fp-section-title">Credits by model</h2>
          <HBars
            label="Credits used by model"
            rows={rows.map((g) => ({
              key: g.key,
              label: g.label,
              value: g.summary.credits,
              text: formatCredits(g.summary.credits),
            }))}
          />
        </section>
        <section>
          <h2 className="mono-label fp-section-title">Carbon by model</h2>
          {withCarbon.length === 0 ? (
            <div className="empty">No carbon estimates for these runs.</div>
          ) : (
            <HBars
              label="Carbon estimate by model"
              rows={withCarbon.map((g) => ({
                key: g.key,
                label: g.label,
                value: g.summary.co2eG ?? 0,
                text: formatCo2eScaled(g.summary.co2eG) ?? NO_ESTIMATE,
              }))}
            />
          )}
        </section>
      </div>
      <table className="mono-table">
        <thead>
          <tr>
            <th>Model</th>
            <th className="num">Runs</th>
            <th className="num">Credits</th>
            <th className="num">CO₂e</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((g) => (
            <tr key={g.key}>
              <td>{g.label}</td>
              <td className="num">{g.runs.length.toLocaleString('en-US')}</td>
              <td className="num">{formatCredits(g.summary.credits)}</td>
              <td className="num">{formatCo2eScaled(g.summary.co2eG) ?? NO_ESTIMATE}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function ChecksTab({ checks }: { checks: ReturnType<typeof filterChecks> }) {
  const counts = useMemo(() => countChecks(checks), [checks])
  const values = counts as unknown as Record<string, number>
  return (
    <div className="stack" style={{ gap: 10 }}>
      <table className="mono-table">
        <thead>
          <tr>
            <th>Check</th>
            <th className="num">Count</th>
            <th>What it means</th>
          </tr>
        </thead>
        <tbody>
          {CHECK_ROWS.map((c) => (
            <tr key={c.key}>
              <td>{c.name}</td>
              <td className="num">{(values[c.key] ?? 0).toLocaleString('en-US')}</td>
              <td>{c.meaning}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="fp-note">
        Counts are for replies in the period, group and model chosen above.
      </div>
    </div>
  )
}
