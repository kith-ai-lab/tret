// Run with `npm test` (node's built-in runner).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  CHECK_WORDS,
  RUN_WORDS,
  calculationsDetail,
  figuresNotIn,
  namedFigures,
  numbersNeedSource,
  numbersNeedSourceDetail,
  pageProblems,
  pick,
  plainTerms,
  showNumbers,
  stopReasonPlain,
  withFigures,
} from '../src/components/shared/plainWords.ts'

test('pick keeps the standard text unless the edition is cohort', () => {
  assert.equal(pick('standard', 'Number check', 'Numbers'), 'Number check')
  assert.equal(pick(undefined, 'Number check', 'Numbers'), 'Number check')
  assert.equal(pick('cohort', 'Number check', 'Numbers'), 'Numbers')
})

test('number badge and panel words', () => {
  assert.equal(numbersNeedSource(8), 'Numbers: 8 need a source')
  assert.equal(numbersNeedSource(1), 'Numbers: 1 needs a source')
  assert.equal(
    numbersNeedSourceDetail(8, { value: '24,732', line: 3 }),
    '8 numbers need a source. Tret could not trace these to a file you gave it, a web page, or a calculation it ran in this session, for example 24,732 (line 3). Check them before you share it.',
  )
  assert.match(numbersNeedSourceDetail(1), /^1 number needs a source\. Tret could not trace this to/)
  assert.equal(showNumbers(8), 'Show the 8 numbers')
})

test('page, calculation and cut-off words', () => {
  assert.equal(CHECK_WORDS.pageOk.label, 'Page: valid')
  assert.equal(pageProblems(2, false), 'Page: 2 problems')
  assert.equal(pageProblems(1, true), 'Page: 1 problem fixed')
  assert.equal(CHECK_WORDS.numbersClean.label, 'Numbers: all traced')
  assert.equal(CHECK_WORDS.calculations.label, 'Calculations: your own method')
  assert.equal(CHECK_WORDS.cutoff.label, 'The reply was too long and stopped.')
  assert.equal(CHECK_WORDS.numbersFixed.label, 'Tret fixed some numbers it could not source')
  assert.match(calculationsDetail(1), /^1 calculation used Tret's own method\. It is not a pre-approved method/)
})

test('run page words', () => {
  assert.equal(RUN_WORDS.header, 'Details: what you asked, what Tret read, what it cost')
  assert.deepEqual([RUN_WORDS.asked, RUN_WORDS.read, RUN_WORDS.cost], ['What you asked', 'What Tret read', 'What it cost'])
  assert.equal(stopReasonPlain('max_tokens'), 'the reply was too long')
  assert.equal(stopReasonPlain('completed'), null)
})

test('plainTerms swaps jargon in cohort only', () => {
  const text = 'The unvetted lane and a vetted method; grounding by the harness: insufficient_data'
  assert.equal(plainTerms('standard', text), text)
  assert.equal(
    plainTerms('cohort', text),
    'The your own method and a approved method; source check by the assistant: not enough data',
  )
})

test('badges name the figures: five at most, then "and N more"', () => {
  assert.equal(namedFigures(['4,200', '12%']), '4,200, 12%')
  assert.equal(namedFigures(['1', '2', '3', '4', '5', '6', '7']), '1, 2, 3, 4, 5 and 2 more')
  assert.equal(namedFigures(['4,200', '4,200', '12%']), '4,200, 12%')
  assert.equal(namedFigures(undefined), '')
  assert.equal(
    withFigures(CHECK_WORDS.numbersFixed.label, ['4,200', '12%']),
    'Tret fixed some numbers it could not source: 4,200, 12%',
  )
  // An old message with nothing recorded keeps the bare label.
  assert.equal(withFigures(CHECK_WORDS.numbersFixed.label, []), CHECK_WORDS.numbersFixed.label)
  assert.equal(withFigures(numbersNeedSource(2), ['58', '2021']), 'Numbers: 2 need a source: 58, 2021')
})

test('figuresNotIn keeps only the flagged figures that are gone from the reply', () => {
  const text = 'Total revenue was 2,360 and the share 12%.'
  assert.deepEqual(figuresNotIn(['2,360', '4,200', '12%'], text), ['4,200'])
  // a figure inside a longer one is not the same figure
  assert.deepEqual(figuresNotIn(['4,200'], 'It was 14,200 and 4,200.5'), ['4,200'])
  assert.deepEqual(figuresNotIn(['12%'], 'about 112% or 0.12%'), ['12%'])
  // every flagged figure still present: nothing is listed
  assert.deepEqual(figuresNotIn(['2,360'], text), [])
  assert.equal(withFigures(CHECK_WORDS.numbersFixed.label, figuresNotIn(['2,360'], text)), CHECK_WORDS.numbersFixed.label)
  // no reply text to look in: keep the whole list
  assert.deepEqual(figuresNotIn(['2,360'], ''), ['2,360'])
  assert.deepEqual(figuresNotIn(['2,360'], undefined), ['2,360'])
})
