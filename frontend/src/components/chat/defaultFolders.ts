import type { ConversationSummary, SessionFolder } from '../../api/client'

/** The folders a new session starts with: the signed-in user's most recently
 *  updated non-archived session that has any. Mirrors the backend fallback
 *  (`_user_recent_folders` in api/chat.py) so the landing screen can show them
 *  and the user can remove them; the UI then always sends the list explicitly.
 *  `conversations` is the list endpoint's order (newest first). A summary
 *  without `created_by` (an older server) is never inherited from. */
export function defaultSessionFolders(
  conversations: ConversationSummary[],
  userId: string | null | undefined,
): SessionFolder[] {
  if (!userId) return []
  for (const c of conversations) {
    if (c.archived_at || c.created_by !== userId) continue
    if (c.folders && c.folders.length > 0) return c.folders
  }
  return []
}
