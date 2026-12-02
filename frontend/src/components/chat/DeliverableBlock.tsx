/** Toolbar for a plain-text file block in a chat reply (markdown, CSV, JSON,
 *  text): a label, Copy, Download and, in a chat, Save to folder. The block's
 *  text is only ever shown as text (children = the escaped code view); this is
 *  never rendered as HTML. HTML blocks have their own sandboxed HtmlPreview. */
import { type ReactNode, useEffect, useRef, useState } from 'react'

import type { SaveFormat } from './deliverables'
import { EditButton, EditSavedNote, FileEditor, useFileEdit } from './FileEditing'
import { SaveToFolder } from './SaveToFolder'
import './chat-thread.css'

export function DeliverableBlock({
  text,
  format,
  filename,
  conversationId,
  messageIndex,
  fence,
  children,
}: {
  text: string
  format: SaveFormat
  filename: string
  /** Chat context: enables "Save to folder". */
  conversationId?: string
  messageIndex?: number
  /** Index among all fenced blocks of the message (what the server saves). */
  fence?: number
  children?: ReactNode
}) {
  const [copied, setCopied] = useState<'ok' | 'err' | null>(null)
  const timer = useRef<number | undefined>(undefined)
  const edit = useFileEdit()
  useEffect(() => () => window.clearTimeout(timer.current), [])

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied('ok')
    } catch {
      setCopied('err')
    }
    window.clearTimeout(timer.current)
    timer.current = window.setTimeout(() => setCopied(null), 2000)
  }

  const download = () => {
    const url = URL.createObjectURL(new Blob([text], { type: `${format.mime};charset=utf-8` }))
    const a = document.createElement('a')
    a.href = url
    a.download = filename
    document.body.appendChild(a)
    a.click()
    a.remove()
    window.setTimeout(() => URL.revokeObjectURL(url), 10_000)
  }

  return (
    <div className="html-preview deliverable-block">
      <div className="html-preview-bar">
        <span className="html-preview-label">{format.label}</span>
        <button type="button" onClick={() => void copy()}>
          {copied === 'ok' ? 'Copied' : copied === 'err' ? 'Copy failed' : 'Copy'}
        </button>
        <button type="button" onClick={download}>
          Download .{format.ext}
        </button>
        {conversationId && messageIndex !== undefined && fence !== undefined && (
          <>
            <SaveToFolder
              filename={filename}
              conversationId={conversationId}
              messageIndex={messageIndex}
              fence={fence}
            />
            <EditButton onClick={edit.start} disabled={edit.editing} />
            <EditSavedNote saved={edit.saved} />
          </>
        )}
      </div>
      {edit.editing && conversationId && messageIndex !== undefined && fence !== undefined ? (
        <FileEditor
          filename={filename}
          initialText={text}
          conversationId={conversationId}
          messageIndex={messageIndex}
          fence={fence}
          onClose={edit.close}
          onSaved={edit.onSaved}
        />
      ) : (
        children
      )}
    </div>
  )
}
