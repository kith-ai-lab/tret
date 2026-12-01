// Run with `npm test` (node's built-in runner).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  DEFAULT_FILTERS,
  bySession,
  carbonByDay,
  countChecks,
  filterChecks,
  filterRuns,
  runsToCsv,
  shortModel,
  sortBy,
  summarize,
} from '../src/components/footprint/aggregate.ts'

const NOW = Date.parse('2026-12-01T12:00:00Z')

function run(over: Record<string, unknown> = {}) {
  return {
    id: 'r1',
    conversation_id: 'c1',
    parent_run_id: null,
    task_type: 'chat',
    status: 'completed',
    model_used: 'anthropic/claude-x',
    input_tokens: 100,
    output_tokens: 50,
    cache_read_tokens: 10,
    cache_write_tokens: 0,
    cost_usd: 0.5,
    energy_wh: 5,
    energy_wh_compute: 4,
    co2e_g: 2,
    co2e_g_low: 1,
    co2e_g_high: 4,
    water_ml: 10,
    avoided_usd: 1.5,
    baseline_usd: 2,
    grid_co2e_basis: 'location_based',
    created_at: '2026-11-30T10:00:00Z',
    started_at: '2026-11-30T10:00:00Z',
    finished_at: '2026-11-30T10:00:12Z',
    ...over,
  }
}

const groupOf = new Map<string, string | null>([
  ['c1', 'g1'],
  ['c2', null],
])

test('shortModel drops the provider prefix', () => {
  assert.equal(shortModel('anthropic/claude-x'), 'claude-x')
  assert.equal(shortModel(null), 'Unknown model')
})

test('filters combine period, group and model', () => {
  const runs = [
    run({ id: 'a' }),
    run({ id: 'old', created_at: '2026-10-01T00:00:00Z' }),
    run({ id: 'ungrouped', conversation_id: 'c2' }),
    run({ id: 'nosession', conversation_id: null }),
    run({ id: 'other', model_used: 'openai/gpt-y' }),
  ]
  const ids = (f: object) => filterRuns(runs as never, { ...DEFAULT_FILTERS, ...f }, groupOf, NOW).map((r) => r.id)
  assert.equal(ids({}).length, 5)
  assert.ok(!ids({ period: '30' }).includes('old'))
  assert.deepEqual(ids({ group: 'none' }).sort(), ['nosession', 'ungrouped'])
  assert.deepEqual(ids({ group: 'g1' }).sort(), ['a', 'old', 'other'])
  assert.deepEqual(ids({ model: 'openai/gpt-y' }), ['other'])
})

test('summary sums credits and never turns a missing estimate into zero', () => {
  const s = summarize([
    run({ id: 'a' }),
    run({ id: 'b', parent_run_id: 'a', cost_usd: 0.25 }),
    run({ id: 'c', co2e_g: null, co2e_g_low: null, co2e_g_high: null, energy_wh: null, water_ml: null, baseline_usd: null, avoided_usd: null }),
  ] as never)
  assert.equal(s.runs, 3)
  assert.equal(s.topLevelRuns, 2)
  assert.equal(s.helperRuns, 1)
  assert.equal(s.credits, 1.25)
  assert.equal(s.co2eG, 4)
  assert.equal(s.co2eLowG, 2)
  assert.equal(s.co2eHighG, 8)
  assert.equal(s.runsWithoutCo2e, 1)
  assert.equal(s.runsWithoutWater, 1)
  assert.equal(s.cheaperPct, 75)
  assert.equal(s.avoidedUsd, 3)
})

test('with no estimates at all the totals are null, not zero', () => {
  const s = summarize([run({ co2e_g: null, energy_wh: null, water_ml: null, baseline_usd: null, avoided_usd: null })] as never)
  assert.equal(s.co2eG, null)
  assert.equal(s.energyWh, null)
  assert.equal(s.waterMl, null)
  assert.equal(s.cheaperPct, null)
})

test('carbon recorded under two bases is not added up', () => {
  const s = summarize([run({}), run({ id: 'b', grid_co2e_basis: 'market_based' })] as never)
  assert.equal(s.carbonMixedBasis, true)
  assert.equal(s.co2eG, null)
  assert.equal(s.credits, 1)
})

test('sessions group runs and label the unattached ones', () => {
  const rows = bySession([run({}), run({ id: 'b', conversation_id: null })] as never, new Map([['c1', 'Plan']]))
  assert.deepEqual(rows.map((g) => g.label).sort(), ['Not in a session', 'Plan'])
})

test('carbon per day skips runs with no estimate and splits by model', () => {
  const bars = carbonByDay([
    run({}),
    run({ id: 'b', model_used: 'openai/gpt-y', co2e_g: 3 }),
    run({ id: 'c', co2e_g: null }),
  ] as never)
  assert.equal(bars.length, 1)
  assert.equal(bars[0].total, 5)
  assert.deepEqual(Object.keys(bars[0].parts).sort(), ['anthropic/claude-x', 'openai/gpt-y'])
})

test('check counts follow the per-reply records', () => {
  const base = { conversation_id: 'c1', run_id: 'x', ts: '2026-11-30T10:00:00Z', model_used: 'm', unsupported_count: 0, own_method_runs: 0, html_problem: false, cut_off: false }
  const c = countChecks([
    { ...base, number_check: 'clean', own_method_runs: 2 },
    { ...base, number_check: 'repaired' },
    { ...base, number_check: 'unresolved', cut_off: true },
    { ...base, number_check: null, html_problem: true },
    { ...base, number_check: 'off' },
  ] as never)
  assert.deepEqual(
    [c.replies, c.checked, c.tracedFirstTime, c.fixedAfterRewrite, c.needSource, c.notChecked, c.ownMethodCalculations, c.pagesWithProblems, c.cutOff],
    [5, 3, 1, 1, 1, 2, 2, 1, 1],
  )
})

test('checks follow the same filters as runs', () => {
  const base = { run_id: 'x', model_used: 'm', number_check: 'clean', unsupported_count: 0, own_method_runs: 0, html_problem: false, cut_off: false }
  const checks = [
    { ...base, conversation_id: 'c1', ts: '2026-11-30T10:00:00Z' },
    { ...base, conversation_id: 'c2', ts: '2026-11-30T10:00:00Z' },
    { ...base, conversation_id: 'c1', ts: '2026-01-01T10:00:00Z' },
  ]
  const n = (f: object) => filterChecks(checks as never, { ...DEFAULT_FILTERS, ...f }, groupOf, NOW).length
  assert.equal(n({}), 3)
  assert.equal(n({ period: '7' }), 2)
  assert.equal(n({ period: '7', group: 'g1' }), 1)
})

test('csv quotes cells and leaves missing figures empty', () => {
  const csv = runsToCsv([run({ co2e_g: null })] as never, new Map([['c1', 'Plan, "v2"']]))
  const [header, line] = csv.trim().split('\n')
  assert.ok(header.startsWith('when,session,run_type'))
  assert.ok(line.includes('"Plan, ""v2"""'))
  const cells = line.split(',')
  assert.ok(cells.includes('top-level'))
  assert.ok(csv.endsWith('\n'))
})

test('sortBy puts nulls last in both directions and is stable', () => {
  const rows = [{ k: 2 }, { k: null }, { k: 1 }, { k: 2 }]
  assert.deepEqual(sortBy(rows, (r) => r.k, 'asc').map((r) => r.k), [1, 2, 2, null])
  assert.deepEqual(sortBy(rows, (r) => r.k, 'desc').map((r) => r.k), [2, 2, 1, null])
})
