/** When to look at a conversation again after a turn, so a file that is still
 *  being saved to the member's folder (autosave, or a manual save answered
 *  "still saving") shows as saved once its upload settles.
 *
 *  Schedule: ~4 s and ~12 s after the reply landed, always; then every 10 s
 *  while any chat save is still pending; never past 2 minutes, except one last
 *  look at 125 s when something was still pending (the server calls a save nobody
 *  decided failed after 120 s, which no earlier check could see). Nothing is
 *  polled when nothing is pending. */

/** A `saved_files` status that is not final: no upload outcome yet. */
export function isPendingSaveStatus(status: string): boolean {
  return status !== 'uploaded' && status !== 'failed' && status !== 'rejected'
}

/** Does any message of the conversation hold a chat save (autosave or a click) that
 *  is still pending? An agent's proposal waiting for a person's approval is not one:
 *  it can wait for days and nothing here would change it. */
export function hasPendingSave(
  conversation: { messages?: { saved_files?: { status: string; chat_save?: boolean }[] }[] } | null | undefined,
): boolean {
  return (conversation?.messages ?? []).some((m) =>
    (m.saved_files ?? []).some((f) => f.chat_save === true && isPendingSaveStatus(f.status)),
  )
}

type SavedFileLike = { finding_id: string; status: string; filename: string }

/** A saved file of the conversation by its finding id, wherever it sits (a save the
 *  server answered "unchanged" for can belong to another block of the reply). */
export function findSavedFile<T extends { finding_id: string }>(
  conversation: { messages?: { saved_files?: T[] }[] } | null | undefined,
  findingId: string | undefined,
): T | null {
  if (!findingId) return null
  for (const m of conversation?.messages ?? []) for (const f of m.saved_files ?? []) if (f.finding_id === findingId) return f
  return null
}

/** The note that replaces "still saving" once the save it waited for has a final status;
 *  null while it is still pending (or not in the conversation yet). */
export function settledSaveNote(
  awaited: Pick<SavedFileLike, 'status' | 'filename'> | null,
): { kind: 'ok' | 'err'; text: string } | null {
  if (!awaited || isPendingSaveStatus(awaited.status)) return null
  return awaited.status === 'uploaded'
    ? { kind: 'ok', text: `Saved ${awaited.filename}` }
    : { kind: 'err', text: 'Could not save the file' }
}

/** Step 0 is the first check (4 s), step 1 the second (12 s, so 8 s later), then every 10 s. */
const STEP_DELAYS_MS = [4000, 8000]
const REPEAT_DELAY_MS = 10_000
/** The first two checks happen whether or not anything is pending yet. */
export const UNCONDITIONAL_STEPS = STEP_DELAYS_MS.length
export const AUTOSAVE_POLL_LIMIT_MS = 120_000
/** One last check, from the start of the chain, just past the server's 120 s: a save
 *  whose process died is marked failed only then. */
export const FINAL_CHECK_AT_MS = 125_000

/** Milliseconds to wait before check number `step`, or null to stop:
 *  after the unconditional steps only while something is pending, and never
 *  beyond the limit (`elapsedMs` is the time already spent in this chain) save
 *  for the one final check when something was still pending at the last one. */
export function nextAutosaveCheck(opts: { step: number; elapsedMs: number; hasPending: boolean }): number | null {
  const { step, elapsedMs, hasPending } = opts
  if (step >= UNCONDITIONAL_STEPS && !hasPending) return null
  const delay = step < UNCONDITIONAL_STEPS ? STEP_DELAYS_MS[step] : REPEAT_DELAY_MS
  if (elapsedMs + delay > AUTOSAVE_POLL_LIMIT_MS) {
    return hasPending && elapsedMs < FINAL_CHECK_AT_MS ? FINAL_CHECK_AT_MS - elapsedMs : null
  }
  return delay
}

/** Fired (on window) by a save that was answered "still saving", so the Chat
 *  view starts checking again. `detail` is the conversation id. */
export const SAVE_PENDING_EVENT = 'tret:save-pending'

export function announcePendingSave(conversationId: string): void {
  if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent(SAVE_PENDING_EVENT, { detail: conversationId }))
}
