/** "Files Tret drafted" under a reply: the files the agent wrote into the
 *  workspace while it worked (they are not in the member's folder until Save).
 *  Each shows as a collapsed card; the text is fetched on first use.
 *
 *  HTML is only ever shown through HtmlPreview (sandboxed iframe, never injected
 *  into this page); markdown through MarkdownDoc; anything else as escaped text. */
import { useQuery } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'

import { api, type ChatDraftedFile, type ChatMessage, refusalMessage } from '../../api/client'
import { MarkdownDoc } from '../shared/MarkdownDoc'
import { draftKind, draftMime, formatSize, groupDrafts, officeKindLabel } from './drafts'
import { EditButton, EditSavedNote, FileEditor, useFileEdit } from './FileEditing'
import { HtmlPreview } from './HtmlPreview'
import { SaveToFolder } from './SaveToFolder'
import './chat-thread.css'

// `append` changes a draft in place, so the key carries its size and last
// write: a grown draft is fetched again instead of showing (and editing) old text.
function useDraftText(file: ChatDraftedFile, enabled: boolean) {
  const documentId = file.document_id
  return useQuery({
    queryKey: ['draft-content', documentId, file.byte_size, file.updated_at],
    queryFn: () => api.draftContent(documentId),
    enabled,
    staleTime: Infinity,
    retry: false,
  })
}

function download(filename: string, text: string, mime: string) {
  const url = URL.createObjectURL(new Blob([text], { type: `${mime};charset=utf-8` }))
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  a.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 10_000)
}

function DraftBody({ file, text }: { file: ChatDraftedFile; text: string }) {
  const kind = draftKind(file.filename)
  const pre = (
    <pre className="md-pre">
      <code>{text}</code>
    </pre>
  )
  if (kind === 'html') {
    return (
      <HtmlPreview html={text} filename={file.filename}>
        {pre}
      </HtmlPreview>
    )
  }
  if (kind === 'markdown') return <MarkdownDoc source={text} className="chat-prose md" />
  return pre
}

/** A Word, PowerPoint or Excel file: no text preview, just its name, kind and size. */
function OfficeCard({
  file,
  kind,
  conversationId,
  messageIndex,
  readOnly,
}: {
  file: ChatDraftedFile
  kind: string
  conversationId: string
  messageIndex: number
  readOnly: boolean
}) {
  const [note, setNote] = useState<string | null>(null)
  const download = async () => {
    try {
      const blob = await api.fetchFileBlob(`/api/documents/${encodeURIComponent(file.document_id)}/content`)
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = file.filename
      document.body.appendChild(a)
      a.click()
      a.remove()
      window.setTimeout(() => URL.revokeObjectURL(url), 10_000)
    } catch {
      setNote('Could not download the file')
    }
  }
  return (
    <div className="html-preview deliverable-block draft-card">
      <div className="html-preview-bar">
        <span className="html-preview-label">{file.filename}</span>
        <span className="draft-meta">
          {kind} · {formatSize(file.byte_size)}
        </span>
        <button type="button" onClick={() => void download()}>
          Download
        </button>
        {!readOnly && (
          <SaveToFolder
            filename={file.filename}
            conversationId={conversationId}
            messageIndex={messageIndex}
            documentId={file.document_id}
          />
        )}
        {note && <span className="html-preview-status err">{note}</span>}
      </div>
    </div>
  )
}

function DraftCard({
  file,
  conversationId,
  messageIndex,
  readOnly = false,
}: {
  file: ChatDraftedFile
  conversationId: string
  messageIndex: number
  /** Superseded drafts: Open / Copy / Download only. */
  readOnly?: boolean
}) {
  const office = officeKindLabel(file.filename)
  if (office !== null) {
    return (
      <OfficeCard
        file={file}
        kind={office}
        conversationId={conversationId}
        messageIndex={messageIndex}
        readOnly={readOnly}
      />
    )
  }
  return (
    <TextDraftCard
      file={file}
      conversationId={conversationId}
      messageIndex={messageIndex}
      readOnly={readOnly}
    />
  )
}

function TextDraftCard({
  file,
  conversationId,
  messageIndex,
  readOnly = false,
}: {
  file: ChatDraftedFile
  conversationId: string
  messageIndex: number
  readOnly?: boolean
}) {
  const [open, setOpen] = useState(false)
  // Content is fetched on the first Open, Copy, Download or Edit.
  const [wanted, setWanted] = useState(false)
  const [note, setNote] = useState<string | null>(null)
  const timer = useRef<number | undefined>(undefined)
  useEffect(() => () => window.clearTimeout(timer.current), [])
  const edit = useFileEdit()
  const content = useDraftText(file, wanted || open)

  const flash = (text: string) => {
    setNote(text)
    window.clearTimeout(timer.current)
    timer.current = window.setTimeout(() => setNote(null), 2000)
  }
  /** The text, fetching it when it is not here yet; null when it cannot be had. */
  const text = async (): Promise<string | null> => {
    setWanted(true)
    const got = content.data ?? (await content.refetch()).data
    if (got === undefined) {
      flash('Could not load the file')
      return null
    }
    return got
  }
  const copy = async () => {
    const t = await text()
    if (t === null) return
    try {
      await navigator.clipboard.writeText(t)
      flash('Copied')
    } catch {
      flash('Copy failed')
    }
  }
  const save = async () => {
    const t = await text()
    if (t !== null) download(file.filename, t, draftMime(file.filename, file.content_type))
  }
  const startEdit = async () => {
    if ((await text()) === null) return
    setOpen(true)
    edit.start()
  }

  return (
    <div className="html-preview deliverable-block draft-card">
      <div className="html-preview-bar">
        <span className="html-preview-label">{file.filename}</span>
        <span className="draft-meta">
          {formatSize(file.byte_size)}
          {file.draft_version > 1 ? ` · draft ${file.draft_version}` : ''}
        </span>
        <button type="button" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
          {open ? 'Close' : 'Open'}
        </button>
        <button type="button" onClick={() => void copy()}>
          Copy
        </button>
        <button type="button" onClick={() => void save()}>
          Download
        </button>
        {!readOnly && (
          <>
            <SaveToFolder
              filename={file.filename}
              conversationId={conversationId}
              messageIndex={messageIndex}
              documentId={file.document_id}
            />
            <EditButton onClick={() => void startEdit()} disabled={edit.editing} />
            <EditSavedNote saved={edit.saved} />
          </>
        )}
        {note && <span className="html-preview-status">{note}</span>}
      </div>
      {open && content.isError && (
        <div className="html-preview-status err">{refusalMessage(content.error)}</div>
      )}
      {open && content.isPending && <div className="html-preview-status">Loading…</div>}
      {edit.editing && content.data !== undefined ? (
        <FileEditor
          filename={file.filename}
          initialText={content.data}
          conversationId={conversationId}
          messageIndex={messageIndex}
          documentId={file.document_id}
          onClose={edit.close}
          onSaved={edit.onSaved}
        />
      ) : (
        open && content.data !== undefined && <DraftBody file={file} text={content.data} />
      )}
    </div>
  )
}

export function DraftedFiles({
  parts,
  conversationId,
  messageIndex,
}: {
  /** The reply's first message and its continuation parts. */
  parts: ChatMessage[]
  conversationId: string
  /** Index of the reply's first message. */
  messageIndex: number
}) {
  const groups = groupDrafts(parts)
  if (groups.length === 0) return null
  return (
    <div className="drafted-files">
      <div className="drafted-files-title">Files Tret drafted</div>
      {groups.map((g) => (
        <div key={g.latest.filename}>
          <DraftCard file={g.latest} conversationId={conversationId} messageIndex={messageIndex} />
          {g.earlier.length > 0 && (
            <div className="drafted-earlier">
              <span>
                Earlier drafts: {g.earlier.map((d) => `${d.filename} (draft ${d.draft_version})`).join(', ')}
              </span>
              {g.earlier.map((d) => (
                <DraftCard
                  key={d.document_id}
                  file={d}
                  conversationId={conversationId}
                  messageIndex={messageIndex}
                  readOnly
                />
              ))}
            </div>
          )}
        </div>
      ))}
    </div>
  )
}
