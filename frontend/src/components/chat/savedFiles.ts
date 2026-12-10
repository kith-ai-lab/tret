// Which saved-file attempts on a reply are still a problem. Pure, so node --test can run it.
import type { ChatSavedFile } from '../../api/client'

type SaveAttempt = Pick<ChatSavedFile, 'filename' | 'status' | 'message' | 'fence' | 'document_id'> &
  Partial<Pick<ChatSavedFile, 'save_key'>>

const VERSION_SUFFIX = /-v\d+(?=\.[^./]+$|$)/

/** What a save is a save OF: the drafted file, else the reply's block, else the
 *  file name without its `-vN` suffix. A retry of a failed save (an autosave pass
 *  or a click) shares this key with the attempt it follows, even when the retry
 *  got a versioned name. */
export function saveTargetKey(f: SaveAttempt): string {
  // The server's key covers an agent's proposal of a drafted file, which keeps the
  // document in its source rather than in `document_id`.
  if (f.save_key) return f.save_key
  if (f.document_id) return `doc:${f.document_id}`
  if (f.message != null && f.fence != null) return `block:${f.message}:${f.fence}`
  return `name:${(f.filename ?? '').replace(VERSION_SUFFIX, '').toLowerCase()}`
}

/** `files` is one entry per save attempt, oldest first. A failed attempt is a
 *  problem only when no later attempt at the same target uploaded. */
export function hasUnresolvedFailure(files: readonly SaveAttempt[]): boolean {
  const recovered = new Set<string>()
  for (let i = files.length - 1; i >= 0; i--) {
    const f = files[i]
    const key = saveTargetKey(f)
    if (f.status === 'uploaded') recovered.add(key)
    else if (f.status === 'failed' && !recovered.has(key)) return true
  }
  return false
}
