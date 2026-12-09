/** Plain-words names for the tools a reply used (cohort edition). Pure, so
 *  `npm test` can import it. Unknown tools get a humanised fallback rather than
 *  the raw id. */

interface ToolLabel {
  /** Past tense, one call: "Read a file". */
  one: string
  /** Past tense, n calls. Absent: the label is the same however often it ran. */
  many?: (n: number) => string
  /** What it is doing right now: "Reading a file". */
  doing: string
}

const LOOKED: ToolLabel = { one: 'Looked in your folder', doing: 'Looking in your folder' }
const READ_FILE: ToolLabel = {
  one: 'Read a file',
  many: (n) => `Read ${n} files`,
  doing: 'Reading a file',
}
const HELPER: ToolLabel = {
  one: 'Asked a helper',
  many: (n) => `Asked ${n} helpers`,
  doing: 'Asking a helper',
}

const LABELS: Record<string, ToolLabel> = {
  list_connected_sources: LOOKED,
  search_connected_files: LOOKED,
  read_connected_file: READ_FILE,
  read_document: READ_FILE,
  run_analysis: { one: 'Calculated', doing: 'Calculating' },
  draft_file: {
    one: 'Wrote a draft',
    many: (n) => `Wrote ${n} drafts`,
    doing: 'Writing a draft',
  },
  calculate: { one: 'Calculated', doing: 'Calculating' },
  measure_file: {
    one: 'Measured a file',
    many: (n) => `Measured ${n} files`,
    doing: 'Measuring a file',
  },
  convert_file: {
    one: 'Made an Office file',
    many: (n) => `Made ${n} Office files`,
    doing: 'Making an Office file',
  },
  web_search: {
    one: 'Searched the web',
    many: (n) => `Searched the web ${n} times`,
    doing: 'Searching the web',
  },
  fetch_url: {
    one: 'Read a web page',
    many: (n) => `Read ${n} web pages`,
    doing: 'Reading a web page',
  },
  import_table: {
    one: 'Imported a table',
    many: (n) => `Imported ${n} tables`,
    doing: 'Importing a table',
  },
  spawn_subagent: HELPER,
  delegate_parallel: HELPER,
  run_harness_task: HELPER,
  propose_connected_write: {
    one: 'Prepared a file to save',
    many: (n) => `Prepared ${n} files to save`,
    doing: 'Preparing a file to save',
  },
}

/** "some_tool_name" -> "Some tool name" (never a raw snake_case id). */
export function humaniseToolName(tool: string): string {
  const words = tool.replace(/[_\-.]+/g, ' ').trim().toLowerCase()
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : 'Step'
}

/** Past-tense label for `count` consecutive calls of `tool`. */
export function toolLabel(tool: string, count = 1): string {
  const l = LABELS[tool]
  if (!l) return count > 1 ? `${humaniseToolName(tool)} (${count}×)` : humaniseToolName(tool)
  return count > 1 && l.many ? l.many(count) : l.one
}

/** Present-tense label for the step running right now. */
export function toolDoingLabel(tool: string): string {
  const l = LABELS[tool]
  return l ? l.doing : `${humaniseToolName(tool)}…`
}

export interface LiveToolCall {
  id: string
  tool: string
  /** Has its result arrived? The last unfinished call is the current step. */
  done: boolean
}

export interface StepSegment {
  text: string
  done: boolean
}

/** Collapse consecutive calls that read the same ("Read 3 files"). Two different
 *  tools with the same label (a folder listing then a folder search) collapse
 *  too, since the member sees one label. */
export function collapseSteps(tools: string[]): { label: string; count: number }[] {
  const out: { tool: string; label: string; count: number }[] = []
  for (const tool of tools) {
    const base = toolLabel(tool, 1)
    const prev = out[out.length - 1]
    if (prev && toolLabel(prev.tool, 1) === base) {
      prev.count += 1
      prev.label = toolLabel(prev.tool, prev.count)
    } else {
      out.push({ tool, label: base, count: 1 })
    }
  }
  return out.map(({ label, count }) => ({ label, count }))
}

/** The steps line for a running turn: finished steps (collapsed) then the
 *  current one, in progressive wording. At most `max` segments are kept (the
 *  most recent); `trimmed` says earlier ones were dropped. */
export function liveSteps(
  calls: LiveToolCall[],
  max = 6,
): { segments: StepSegment[]; trimmed: boolean } {
  const lastOpen = calls.length > 0 && !calls[calls.length - 1].done
  const finished = lastOpen ? calls.slice(0, -1) : calls
  const segments: StepSegment[] = collapseSteps(finished.map((c) => c.tool)).map((s) => ({
    text: s.label,
    done: true,
  }))
  if (lastOpen) segments.push({ text: toolDoingLabel(calls[calls.length - 1].tool), done: false })
  const trimmed = segments.length > max
  return { segments: trimmed ? segments.slice(-max) : segments, trimmed }
}
