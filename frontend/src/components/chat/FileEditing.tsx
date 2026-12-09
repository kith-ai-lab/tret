/** "Edit" for a file in a chat reply: swaps the block for a text box; "Save as
 *  new version" sends the member's text to the server, which saves it as the
 *  next version of the name (`<stem>-vN.<ext>`). The reply's original text
 *  stays as Tret wrote it. */
import { useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'

import { chatFilesApi, refusalMessage, type SaveFileResult } from '../../api/client'
import { announcePendingSave } from './autosavePoll'
import { FolderSelect, NoTargetButton, unchangedText, useMountedLock, useSaveTargets } from './SaveToFolder'
import './chat-thread.css'

/** What a host (block toolbar or draft card) needs to run the editor. */
export function useFileEdit() {
  const [editing, setEditing] = useState(false)
  const [saved, setSaved] = useState<SaveFileResult | null>(null)
  return {
    editing,
    saved,
    start: () => {
      setSaved(null)
      setEditing(true)
    },
    close: () => setEditing(false),
    onSaved: (r: SaveFileResult) => {
      setSaved(r)
      setEditing(false)
    },
  }
}

export function EditButton({ onClick, disabled }: { onClick: () => void; disabled?: boolean }) {
  return (
    <button type="button" onClick={onClick} disabled={disabled} title="Change the text, then save it as a new version">
      Edit
    </button>
  )
}

/** "✓ Saved as name (your edit)" after a successful edit save. */
export function EditSavedNote({ saved }: { saved: SaveFileResult | null }) {
  if (!saved) return null
  return (
    <span className="html-preview-status ok">
      ✓ Saved as{' '}
      {saved.web_url ? (
        <a href={saved.web_url} target="_blank" rel="noopener noreferrer">
          {saved.filename}
        </a>
      ) : (
        saved.filename
      )}{' '}
      (your edit)
    </span>
  )
}

export function FileEditor({
  filename,
  initialText,
  conversationId,
  messageIndex,
  fence,
  documentId,
  onClose,
  onSaved,
}: {
  filename: string
  initialText: string
  conversationId: string
  messageIndex: number
  /** What was edited: a fenced block of the reply... */
  fence?: number
  /** ...or a drafted file. */
  documentId?: string
  onClose: () => void
  onSaved: (result: SaveFileResult) => void
}) {
  const queryClient = useQueryClient()
  const s = useSaveTargets(conversationId)
  const [text, setText] = useState(initialText)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const { lock, mounted } = useMountedLock()
  const unchanged = text === initialText || text.trim() === ''

  const save = async () => {
    if (lock.current || unchanged) return
    lock.current = true
    setSaving(true)
    setError(null)
    setNotice(null)
    try {
      const result = await chatFilesApi.saveFile(conversationId, {
        filename,
        message: messageIndex,
        ...(documentId ? { document_id: documentId } : { fence }),
        content: text,
        target_slug: s.slug || undefined,
      })
      if (result.unchanged || result.status === 'pending') {
        // The same bytes are already saved (or still uploading): not a failure, and no new version.
        void queryClient.invalidateQueries({ queryKey: ['conversation', conversationId] })
        if (result.status === 'pending') announcePendingSave(conversationId)
        if (mounted.current) setNotice(unchangedText(result))
      } else if (result.status === 'uploaded') {
        void queryClient.invalidateQueries({ queryKey: ['conversation', conversationId] })
        if (mounted.current) onSaved(result)
      } else if (mounted.current) {
        setError(result.error ?? 'Could not save the file')
      }
    } catch (err) {
      if (mounted.current) setError(refusalMessage(err))
    } finally {
      lock.current = false
      if (mounted.current) setSaving(false)
    }
  }

  return (
    <div className="file-editor">
      <textarea
        className="file-editor-text"
        value={text}
        onChange={(e) => setText(e.target.value)}
        rows={20}
        spellCheck={false}
        aria-label={`Edit ${filename}`}
      />
      <div className="html-preview-bar file-editor-actions">
        <FolderSelect s={s} />
        {s.noTarget ? (
          <NoTargetButton s={s} label="Save as new version" />
        ) : (
          <button type="button" onClick={() => void save()} disabled={saving || unchanged}>
            {saving ? 'Saving…' : 'Save as new version'}
          </button>
        )}
        <button type="button" onClick={onClose} disabled={saving}>
          Cancel
        </button>
        {s.noTarget && !s.chooseFolder && <span className="html-preview-status">{s.reason}</span>}
        {notice && <span className="html-preview-status ok">{notice}</span>}
        {error && <span className="html-preview-status err">{error}</span>}
      </div>
    </div>
  )
}
