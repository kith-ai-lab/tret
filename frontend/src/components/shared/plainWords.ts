/** Plain words for the cohort edition ("Tret Learning"): one place to edit.
 *
 *  The standard edition keeps today's technical wording; every string here is
 *  the cohort alternative. Callers pick with `isCohort(edition)` and fall back
 *  to the standard text, so a missing entry can never blank a label. */
import type { Edition } from '../../edition'

export const isCohort = (edition: Edition | undefined): boolean => edition === 'cohort'

/** Pick the cohort text in the cohort edition, the standard text otherwise. */
export function pick<T>(edition: Edition | undefined, standard: T, cohort: T): T {
  return isCohort(edition) ? cohort : standard
}

// ── Technical terms, wherever they surface in the cohort UI ──
const TERMS: Array<[RegExp, string]> = [
  [/\bunvetted lane\b/gi, 'your own method'],
  [/\bunvetted\b/gi, 'your own method'],
  [/\bvetted methods?\b/gi, 'approved method'],
  [/\bgrounding\b/gi, 'source check'],
  [/\bharness(es)?\b/gi, 'assistant$1'],
  [/\binsufficient_data\b/g, 'not enough data'],
]

/** Swap the technical terms in a sentence for plain ones (cohort only). */
export function plainTerms(edition: Edition | undefined, text: string): string {
  if (!isCohort(edition)) return text
  return TERMS.reduce((acc, [re, to]) => acc.replace(re, to), text)
}

// ── Checks under a reply (ChecksBar) ──
export const CHECK_WORDS = {
  numbersOff: {
    label: 'Numbers: not checked',
    detail: 'The number check is turned off in Settings, so the numbers in this reply were not checked.',
  },
  numbersSkipped: {
    label: 'Numbers: nothing to check against',
    detail: 'Tret did not read any files or pages in this turn, so there was nothing to check numbers against.',
  },
  numbersClean: {
    label: 'Numbers: all traced',
    detail:
      'Every number in this reply traces to a file you gave Tret, a web page, or a calculation it ran in this session.',
  },
  numbersFixed: { label: 'Tret fixed some numbers it could not source' },
  pageOk: {
    label: 'Page: valid',
    detail: 'The page is valid. No unclosed tags, no broken tables, and the file is complete.',
  },
  cutoff: { label: 'The reply was too long and stopped.' },
  steps: { label: 'Stopped at the step limit', detail: 'Tret reached its step limit. What it had so far was kept.' },
  garbledStopped: 'The reply got stuck repeating itself and stopped',
  garbledRetried: 'The reply got stuck repeating itself and was retried',
  calculations: { label: 'Calculations: your own method', link: 'see how it was calculated' },
} as const

export function numbersNeedSource(count: number): string {
  return `Numbers: ${count} need${count === 1 ? 's' : ''} a source`
}

/** At most `max` distinct figures, then "and N more": "4,200, 12% and 3 more". */
export function namedFigures(values: readonly string[] | null | undefined, max = 5): string {
  const unique = [...new Set((values ?? []).map((v) => String(v).trim()).filter(Boolean))]
  if (unique.length <= max) return unique.join(', ')
  return `${unique.slice(0, max).join(', ')} and ${unique.length - max} more`
}

/** A badge label followed by the figures it is about: "Label: 4,200, 12%". */
export function withFigures(label: string, values: readonly string[] | null | undefined): string {
  const named = namedFigures(values)
  return named ? `${label}: ${named}` : label
}

const escapeRegExp = (v: string): string => v.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')

/** The figures that do NOT appear in `text` as written ("4,200" is not found inside "14,200" or
 *  "4,200.5"). With no text to look in, every figure is kept: nothing can be said to still be there. */
export function figuresNotIn(figures: readonly string[], text: string | null | undefined): string[] {
  if (!text) return [...figures]
  return figures.filter(
    (f) => !new RegExp(`(?<![0-9])(?<![0-9][.,])${escapeRegExp(f)}(?![0-9]|[.,][0-9])`).test(text),
  )
}

export function numbersNeedSourceDetail(count: number, example?: { value: string; line: number }): string {
  const lead = `${count} ${count === 1 ? 'number needs' : 'numbers need'} a source.`
  const eg = example ? `, for example ${example.value} (line ${example.line})` : ''
  return `${lead} Tret could not trace ${count === 1 ? 'this' : 'these'} to a file you gave it, a web page, or a calculation it ran in this session${eg}. Check ${count === 1 ? 'it' : 'them'} before you share it.`
}

export const showNumbers = (count: number): string => `Show the ${count} ${count === 1 ? 'number' : 'numbers'}`
export const hideNumbers = (count: number): string => `Hide the ${count} ${count === 1 ? 'number' : 'numbers'}`

export function pageProblems(count: number, fixed: boolean): string {
  return `Page: ${count} ${count === 1 ? 'problem' : 'problems'}${fixed ? ' fixed' : ''}`
}

export function calculationsDetail(count: number): string {
  return `${count} ${count === 1 ? 'calculation used' : 'calculations used'} Tret's own method. It is not a pre-approved method, so the steps, the inputs and the code are saved with the file.`
}

// ── Run page (RunDetail) ──
export const RUN_WORDS = {
  header: 'Details: what you asked, what Tret read, what it cost',
  asked: 'What you asked',
  read: 'What Tret read',
  cost: 'What it cost',
} as const

/** Stop reasons as a member reads them. */
export function stopReasonPlain(reason: string | null | undefined): string | null {
  switch (reason) {
    case 'max_tokens':
      return 'the reply was too long'
    case 'out_of_steps':
      return 'hit the step limit'
    case 'degenerate_output':
      return 'the reply got stuck repeating itself'
    default:
      return null
  }
}

// ── Settings, Guardrails (the catalog text itself comes from the backend) ──
export const GUARDRAIL_WORDS = {
  intro:
    'The checks Tret applies to its own work. Some never change, some you can adjust for this workspace, and some are set by whoever runs Tret.',
  defaultOption: 'Usual limit',
  noHelpers: '0 (no helpers)',
  shown: {
    noCap: 'usual limit',
    serverDefault: 'server default',
    noLimit: 'no limit',
  },
  runBlock: {
    title: 'Checks on this task',
    stopped: 'Stopped early',
    labels: {
      number_check: 'Number check',
      repair_attempts: 'Fix attempts',
      html_check: 'Page check',
      web_research: 'Web research',
      spend_cap_usd: 'Limit per task (USD)',
      max_subagents: 'Helpers at once',
    } as Record<string, string>,
    serverSettings: 'Server settings',
    page: 'Page',
    fixedOnce: '(fixed once)',
    fixOverhead: 'Extra work to fix replies',
    stuck: 'Reply got stuck repeating itself',
  },
} as const
