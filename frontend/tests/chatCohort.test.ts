// Run with `npm test` (node's built-in runner).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { collapseSteps, humaniseToolName, liveSteps, toolLabel } from '../src/components/chat/toolLabels.ts'
import { modelDisplayName, prettifyModelId } from '../src/components/chat/modelNames.ts'
import {
  contextFraction,
  formatCredits,
  formatGrams,
  sessionTotals,
} from '../src/components/chat/sessionTotals.ts'

test('tool labels: plain words, pluralised when repeated', () => {
  assert.equal(toolLabel('list_connected_sources'), 'Looked in your folder')
  assert.equal(toolLabel('search_connected_files', 3), 'Looked in your folder')
  assert.equal(toolLabel('read_connected_file'), 'Read a file')
  assert.equal(toolLabel('read_document', 10), 'Read 10 files')
  assert.equal(toolLabel('run_analysis'), 'Calculated')
  assert.equal(toolLabel('spawn_subagent'), 'Asked a helper')
  assert.equal(toolLabel('propose_connected_write'), 'Prepared a file to save')
})

test('tool labels: unknown tools are humanised', () => {
  assert.equal(humaniseToolName('look_up_grid_factor'), 'Look up grid factor')
  assert.equal(toolLabel('look_up_grid_factor'), 'Look up grid factor')
})

test('collapseSteps merges consecutive identical labels only', () => {
  const out = collapseSteps([
    'list_connected_sources',
    'search_connected_files',
    'read_connected_file',
    'read_document',
    'read_connected_file',
    'run_analysis',
    'read_document',
  ])
  assert.deepEqual(
    out.map((s) => s.label),
    ['Looked in your folder', 'Read 3 files', 'Calculated', 'Read a file'],
  )
})

test('liveSteps: done steps then the current one in progressive wording', () => {
  const { segments, trimmed } = liveSteps([
    { id: '1', tool: 'list_connected_sources', done: true },
    { id: '2', tool: 'read_connected_file', done: true },
    { id: '3', tool: 'read_connected_file', done: true },
    { id: '4', tool: 'run_analysis', done: false },
  ])
  assert.equal(trimmed, false)
  assert.deepEqual(segments, [
    { text: 'Looked in your folder', done: true },
    { text: 'Read 2 files', done: true },
    { text: 'Calculating', done: false },
  ])
  assert.deepEqual(liveSteps([]).segments, [])
})

test('liveSteps keeps only the most recent segments', () => {
  const tools = ['web_search', 'fetch_url', 'run_analysis', 'draft_file', 'import_table', 'read_document', 'spawn_subagent']
  const { segments, trimmed } = liveSteps(
    tools.map((tool, i) => ({ id: String(i), tool, done: true })),
    3,
  )
  assert.equal(trimmed, true)
  assert.equal(segments.length, 3)
  assert.equal(segments[2].text, 'Asked a helper')
})

test('model names: prettify ids', () => {
  assert.equal(prettifyModelId('moonshotai/kimi-k3'), 'Kimi K3')
  assert.equal(prettifyModelId('moonshotai/kimi-k3.1-pro'), 'Kimi K3.1 Pro')
  assert.equal(prettifyModelId('deepseek/deepseek-v4'), 'Deepseek V4')
  assert.equal(prettifyModelId('openai/gpt-5-mini'), 'GPT 5 Mini')
  assert.equal(prettifyModelId('claude-opus-4-5'), 'Claude Opus 4.5')
  assert.equal(prettifyModelId('meta/llama-3.1-70b-instruct:free'), 'Llama 3.1 70B Instruct')
})

test('model names: catalog display name wins unless it is just the id', () => {
  const catalog = [
    { id: 'a/b-1', display_name: 'Fancy One' },
    { id: 'moonshotai/kimi-k3', display_name: 'moonshotai/kimi-k3' },
  ]
  assert.equal(modelDisplayName('a/b-1', catalog), 'Fancy One')
  assert.equal(modelDisplayName('moonshotai/kimi-k3', catalog), 'Kimi K3')
  assert.equal(modelDisplayName('moonshotai/kimi-k3'), 'Kimi K3')
})

function msg(over: Record<string, unknown>) {
  return { role: 'assistant', content: '', run_id: 'r', ts: '', ...over } as never
}

test('sessionTotals sums assistant messages and leaves unknowns null', () => {
  const t = sessionTotals([
    { role: 'user', content: 'hi', run_id: null, ts: '' } as never,
    msg({
      cost_usd: 0.5,
      avoided_usd: 1.5,
      co2e_g: 10,
      co2e_g_low: 5,
      co2e_g_high: 20,
      energy_wh: 2,
      input_tokens: 1000,
      model_used: 'a/b',
      activity: [{ tool: 'read_connected_file', summary: '' }, { tool: 'run_analysis', summary: '' }],
      saved_files: [{}],
    }),
    msg({
      cost_usd: 0.3,
      avoided_usd: 0.7,
      co2e_g: 30,
      co2e_g_low: 15,
      co2e_g_high: 60,
      energy_wh: 3,
      input_tokens: 4000,
      model_used: 'c/d',
      activity: [{ tool: 'read_document', summary: '' }],
      energy: { water: { water_ml: 12 } },
    }),
    msg({ continuation: true, cost_usd: 0.2 }),
  ])
  assert.ok(Math.abs(t.credits - 1.0) < 1e-9)
  assert.equal(t.belowTopModelPct, 73) // avoided 2.2 of a 3.0 baseline
  assert.equal(t.co2eG, 40)
  assert.equal(t.co2eLowG, 20)
  assert.equal(t.co2eHighG, 80)
  assert.equal(t.energyWh, 5)
  assert.equal(t.waterMl, 12)
  assert.equal(t.replies, 2)
  assert.equal(t.filesSaved, 1)
  assert.equal(t.filesRead, 2)
  assert.equal(t.contextTokens, 4000)
  assert.equal(t.contextModel, 'c/d')
})

test('sessionTotals: nothing recorded stays null, not 0', () => {
  const t = sessionTotals([msg({ cost_usd: 0.1 })])
  assert.equal(t.co2eG, null)
  assert.equal(t.energyWh, null)
  assert.equal(t.waterMl, null)
  assert.equal(t.belowTopModelPct, null)
  assert.equal(t.contextTokens, null)
})

test('sessionTotals: a surcharge never reads as "below a top model"', () => {
  const t = sessionTotals([msg({ cost_usd: 2, avoided_usd: -1 })])
  assert.equal(t.belowTopModelPct, null)
})

test('formatters', () => {
  assert.equal(formatCredits(0.8), '0.80')
  assert.equal(formatCredits(0.001), '<0.01')
  assert.equal(formatCredits(0), '0.00')
  assert.equal(formatGrams(40), '40 g')
  assert.equal(formatGrams(2.46), '2.5 g')
  assert.equal(formatGrams(0.123), '0.12 g')
  assert.equal(formatGrams(2400), '2.4 kg')
  assert.equal(contextFraction(500, 1000), 0.5)
  assert.equal(contextFraction(5000, 1000), 1)
  assert.equal(contextFraction(null, 1000), null)
  assert.equal(contextFraction(5, null), null)
})
