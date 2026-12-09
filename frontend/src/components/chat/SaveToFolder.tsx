/** "Save to folder" for the file-like blocks of a chat reply (HTML, markdown,
 *  CSV, JSON, text), and "Save all" for a reply with several of them.
 *
 *  Nothing here sends content: the server reads the bytes from the stored
 *  message (`chatFilesApi.saveFile` names only the message and block). A save
 *  never overwrites: a name already in the folder gets a renamed second file,
 *  and the message reports the name actually written. */
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from 'react'

import {
  api,
  chatFilesApi,
  type ChatSavedFile,
  type ConversationDetail,
  refusalMessage,
  type SaveFileResult,
} from '../../api/client'
import { announcePendingSave, findSavedFile, isPendingSaveStatus, settledSaveNote } from './autosavePoll'
import type { SaveableBlock } from './deliverables'
import './chat-thread.css'

const NO_FOLDER_REASON =
  'No output folder set. Attach a folder to this session (+ → Add OneDrive folder) or add an output folder in Settings → Connections.'

/** Provided by the Chat view: opens the same folder picker as the composer's "+"
 *  menu and attaches the pick to the session. Absent outside the chat view. */
const FolderChooserContext = createContext<(() => void) | null>(null)
export const FolderChooserProvider = FolderChooserContext.Provider

// The folder a member picked in one Save's dropdown is the folder for every
// Save and Save all of that conversation: a tiny external store, not state per button.
const choices = new Map<string, string>()
const listeners = new Set<() => void>()
function useFolderChoice(conversationId: string): [string, (slug: string) => void] {
  const slug = useSyncExternalStore(
    (cb) => {
      listeners.add(cb)
      return () => listeners.delete(cb)
    },
    () => choices.get(conversationId) ?? '',
  )
  const set = useCallback(
    (next: string) => {
      choices.set(conversationId, next)
      listeners.forEach((l) => l())
    },
    [conversationId],
  )
  return [slug, set]
}

export function useSaveTargets(conversationId: string) {
  const query = useQuery({
    queryKey: ['write-targets', conversationId],
    queryFn: () => chatFilesApi.writeTargets(conversationId),
    staleTime: 30_000,
    retry: false,
  })
  const targets = query.data?.targets ?? []
  const [chosen, setChosen] = useFolderChoice(conversationId)
  // A choice that is no longer a target (folder removed) falls back to the first.
  const slug = targets.some((t) => t.slug === chosen) ? chosen : (targets[0]?.slug ?? '')
  const chooseFolder = useContext(FolderChooserContext)
  const noTarget = query.isSuccess && targets.length === 0
  const reason = query.data?.reason_if_none ?? NO_FOLDER_REASON
  return { targets, slug, setSlug: setChosen, chooseFolder, noTarget, reason }
}

/** The newest autosaved file of this block (cohort edition), read from the
 *  conversation the Chat view already holds: the entries sit on the reply's
 *  messages (a continuation's own run carries the blocks it wrote). */
function useAutoSaved(
  conversationId: string,
  messageIndex: number,
  fence?: number,
  documentId?: string,
): {
  saved: ChatSavedFile | null
  entry: ChatSavedFile | null
  /** Any saved file of the conversation by its finding id (a save made from another block of the same reply). */
  byFinding: (findingId: string | undefined) => ChatSavedFile | null
} {
  // Reads the conversation the Chat view already fetches. The queryFn is the
  // real one (not skipToken): an invalidation after a save may refetch through
  // this observer's options, and skipToken would make that refetch fail.
  const conversation = useQuery<ConversationDetail>({
    queryKey: ['conversation', conversationId],
    queryFn: () => api.getConversation(conversationId),
    staleTime: Infinity,
    refetchOnMount: false,
    refetchOnWindowFocus: false,
  }).data
  const messages = conversation?.messages ?? []
  const byFinding = (findingId: string | undefined) => findSavedFile(conversation, findingId)
  if ((fence === undefined && !documentId) || !conversation) return { saved: null, entry: null, byFinding }
  let found: ChatSavedFile | null = null
  // The newest save of this block whatever its status: a pending one is still uploading.
  let entry: ChatSavedFile | null = null
  for (let i = messageIndex; i < messages.length; i++) {
    if (i > messageIndex && !messages[i].continuation && messages[i].role === 'assistant') break
    for (const f of messages[i].saved_files ?? []) {
      const mine = documentId ? f.document_id === documentId : f.message === messageIndex && f.fence === fence
      if (mine && f.chat_save) entry = f
      if (!f.auto || f.status !== 'uploaded') continue
      if (mine) found = f
    }
  }
  return { saved: found, entry, byFinding }
}

/** `pendingSave`: the note says the earlier save is still uploading; the saved-file entry
 *  with `findingId` (the save the server answered with, which may belong to another block)
 *  settles it. */
type Note = { kind: 'ok' | 'err'; text: string; pendingSave?: boolean; findingId?: string } | null

export function useMountedLock() {
  const lock = useRef(false)
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])
  return { lock, mounted }
}

function savedText(result: SaveFileResult): string {
  return `Saved ${result.filename} to tret/${result.audit_filename ? ' (audit file written too)' : ''}`
}

/** Saving identical content again writes nothing: say which save already has it. */
export function unchangedText(result: SaveFileResult): string {
  if (result.status === 'pending') return `Still saving ${result.filename} — it will appear in the folder shortly`
  return `Already saved as ${result.filename} — nothing has changed`
}

export function FolderSelect({ s }: { s: ReturnType<typeof useSaveTargets> }) {
  if (s.targets.length < 2) return null
  return (
    <select value={s.slug} onChange={(e) => s.setSlug(e.target.value)} aria-label="Folder to save to">
      {s.targets.map((t) => (
        <option key={t.slug} value={t.slug}>
          {t.label}
        </option>
      ))}
    </select>
  )
}

/** The button label/behaviour when there is nowhere to save yet. */
export function NoTargetButton({ s, label = 'Save to folder' }: { s: ReturnType<typeof useSaveTargets>; label?: string }) {
  return s.chooseFolder ? (
    <button type="button" onClick={s.chooseFolder} title="Pick a OneDrive folder to attach to this session">
      Choose folder…
    </button>
  ) : (
    <button type="button" disabled title={s.reason}>
      {label}
    </button>
  )
}

export function SaveToFolder({
  filename,
  conversationId,
  messageIndex,
  fence,
  block,
  documentId,
}: {
  filename: string
  conversationId: string
  messageIndex: number
  /** Index among all fenced blocks of the reply (preferred). */
  fence?: number
  /** A drafted file: the server saves that document (no fence is sent). */
  documentId?: string
  /** Legacy html-only index; used only when `fence` is not given. */
  block?: number | null
}) {
  const queryClient = useQueryClient()
  const s = useSaveTargets(conversationId)
  const [saving, setSaving] = useState(false)
  const [message, setMessage] = useState<Note>(null)
  // The lock is a ref (not the `saving` state) so a double click cannot post twice.
  const { lock, mounted } = useMountedLock()
  const { saved: auto, entry, byFinding } = useAutoSaved(conversationId, messageIndex, fence, documentId)
  // A save of this file that is still uploading (autosave, or an earlier click):
  // no active Save button until it ends (the Chat view keeps refetching meanwhile).
  const entryPending = !!entry && isPendingSaveStatus(entry.status)
  let shown = message
  // The save the note is about: the one the server named, wherever it sits in the
  // conversation (it can belong to another block), else this block's own.
  const awaited = message?.pendingSave ? (byFinding(message.findingId) ?? (message.findingId ? null : entry)) : null
  // Once it has ended, say how it went instead of "still saving".
  shown = (message?.pendingSave ? settledSaveNote(awaited) : null) ?? shown
  const waiting = entryPending || (shown?.pendingSave ?? false)

  const save = async () => {
    if (lock.current) return
    lock.current = true
    setSaving(true)
    setMessage(null)
    try {
      const result = await chatFilesApi.saveFile(conversationId, {
        filename,
        message: messageIndex,
        ...(documentId
          ? { document_id: documentId }
          : fence !== undefined
            ? { fence }
            : { block: block ?? null }),
        target_slug: s.slug || undefined,
      })
      if (!mounted.current) return
      if (result.unchanged) {
        const stillSaving = result.status === 'pending'
        setMessage({ kind: 'ok', text: unchangedText(result), pendingSave: stillSaving, findingId: result.finding_id })
        void queryClient.invalidateQueries({ queryKey: ['conversation', conversationId] })
        if (stillSaving) announcePendingSave(conversationId)
      } else if (result.status === 'uploaded') {
        setMessage({ kind: 'ok', text: savedText(result) })
        void queryClient.invalidateQueries({ queryKey: ['conversation', conversationId] })
      } else {
        setMessage({ kind: 'err', text: result.error ?? 'Could not save the file' })
      }
    } catch (err) {
      if (mounted.current) setMessage({ kind: 'err', text: refusalMessage(err) })
    } finally {
      lock.current = false
      if (mounted.current) setSaving(false)
    }
  }

  return (
    <>
      <FolderSelect s={s} />
      {auto && !shown && (
        <span className="html-preview-status ok" title={auto.path ?? undefined}>
          ✓ Saved as {auto.filename}
        </span>
      )}
      {s.noTarget ? (
        <NoTargetButton s={s} />
      ) : (
        <button
          type="button"
          onClick={() => void save()}
          disabled={saving || waiting}
          title="Save this file into the folder, in a tret/ subfolder, as the next version (nothing is overwritten)"
        >
          {saving ? 'Saving…' : waiting ? 'Saving to folder…' : auto ? 'Save a new version' : 'Save to folder'}
        </button>
      )}
      {s.noTarget && !shown && !s.chooseFolder && <span className="html-preview-status">{s.reason}</span>}
      {shown && <span className={`html-preview-status ${shown.kind}`}>{shown.text}</span>}
    </>
  )
}

/** One button that saves every saveable block of a reply, in order, one POST
 *  after another; then says how many were saved and which failed. */
export function SaveAll({
  conversationId,
  messageIndex,
  blocks,
}: {
  conversationId: string
  messageIndex: number
  blocks: SaveableBlock[]
}) {
  const queryClient = useQueryClient()
  const s = useSaveTargets(conversationId)
  const [saving, setSaving] = useState(false)
  const [message, setMessage] = useState<Note>(null)
  const { lock, mounted } = useMountedLock()

  if (blocks.length < 2) return null

  const saveAll = async () => {
    if (lock.current) return
    lock.current = true
    setSaving(true)
    setMessage(null)
    const saved: string[] = []
    let unchanged = 0
    const failed: string[] = []
    for (const b of blocks) {
      try {
        const result = await chatFilesApi.saveFile(conversationId, {
          filename: b.filename,
          message: messageIndex,
          fence: b.fence,
          target_slug: s.slug || undefined,
        })
        if (result.unchanged) unchanged += 1
        else if (result.status === 'uploaded') saved.push(result.filename)
        else failed.push(`${b.filename} (${result.error ?? 'could not save'})`)
      } catch (err) {
        failed.push(`${b.filename} (${refusalMessage(err)})`)
      }
    }
    void queryClient.invalidateQueries({ queryKey: ['conversation', conversationId] })
    lock.current = false
    if (!mounted.current) return
    setSaving(false)
    const head =
      `Saved ${saved.length} of ${blocks.length} to tret/${saved.length ? `: ${saved.join(', ')}` : ''}` +
      (unchanged ? ` (${unchanged} already saved, unchanged)` : '')
    setMessage(
      failed.length
        ? { kind: 'err', text: `${head}. Not saved: ${failed.join('; ')}` }
        : { kind: 'ok', text: head },
    )
  }

  return (
    <div className="save-all html-preview-bar">
      <FolderSelect s={s} />
      {s.noTarget ? (
        <NoTargetButton s={s} label={`Save all (${blocks.length})`} />
      ) : (
        <button
          type="button"
          onClick={() => void saveAll()}
          disabled={saving}
          title="Save every file in this reply into the folder, in a tret/ subfolder"
        >
          {saving ? 'Saving…' : `Save all (${blocks.length})`}
        </button>
      )}
      {s.noTarget && !message && !s.chooseFolder && <span className="html-preview-status">{s.reason}</span>}
      {message && <span className={`html-preview-status ${message.kind}`}>{message.text}</span>}
    </div>
  )
}
