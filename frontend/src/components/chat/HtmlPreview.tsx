/** Toolbar for an HTML deliverable in a chat reply (Learning round R19).
 *
 *  **Safety — the property that must not regress.** A deliverable is
 *  model-authored HTML and may contain scripts. It is only ever shown inside an
 *  `<iframe sandbox="allow-scripts">` WITHOUT `allow-same-origin`, so its
 *  scripts run in an opaque origin: no app cookies, no app storage, no calls to
 *  `/api` as the signed-in user. Do not add `allow-same-origin`, and never hand
 *  the raw HTML to `window.open`/a blob URL as a top-level document — that
 *  would run it with the app's origin. "Open in new tab" therefore opens a
 *  wrapper page that contains nothing but the same sandboxed iframe.
 */
import { type ReactNode, useState } from 'react'

import { BrowserOnlyNote } from '../../teams/BrowserOnlyNote'
import { isTeamsMode } from '../../teams/session'
import { htmlTitleSlug, isFullHtmlDocument } from './deliverables'
import { EditButton, EditSavedNote, FileEditor, useFileEdit } from './FileEditing'
import { SaveToFolder } from './SaveToFolder'
import './chat-thread.css'

export { isFullHtmlDocument }

/** The sandbox tokens for every deliverable frame. Exported for tests. */
export const HTML_SANDBOX = 'allow-scripts'

function escapeAttr(value: string): string {
  return value.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;')
}

/** The only document that ever gets its own tab: a sandboxed iframe and nothing else. */
export function buildWrapperPage(html: string, title = 'Preview'): string {
  return (
    '<!doctype html><html><head><meta charset="utf-8">' +
    `<title>${escapeAttr(title)}</title>` +
    '<style>html,body{margin:0;height:100%}iframe{border:0;width:100%;height:100%;background:#fff}</style>' +
    '</head><body>' +
    `<iframe sandbox="${HTML_SANDBOX}" srcdoc="${escapeAttr(html)}" title="${escapeAttr(title)}"></iframe>` +
    '</body></html>'
  )
}

/** A filename for the download/save: the document's <title>, else the reply's
 *  own name (its first heading), else a default. */
export function deliverableFilename(html: string, fallback = 'deliverable'): string {
  return `${htmlTitleSlug(html) || fallback}.html`
}

/** Where the server serves block `block` of assistant message `message` with
 *  its own sandbox CSP (scripts run in an opaque origin). */
export function previewUrl(conversationId: string, message: number, block: number): string {
  return `/api/chat/${encodeURIComponent(conversationId)}/preview?message=${message}&block=${block}`
}

export function HtmlPreview({
  html,
  conversationId,
  messageIndex,
  block,
  fence,
  filename: suggestedName,
  serverUrl: serverEndpoint,
  children,
}: {
  html: string
  /** Chat context: enables "Save to folder". Absent outside chat. */
  conversationId?: string
  runId?: string | null
  /** Which stored assistant message and HTML block this is: "Save to folder"
   *  sends these, and the server reads the bytes itself (never from the client). */
  messageIndex?: number
  block?: number
  /** Index among ALL fenced blocks of the message: what Save sends. */
  fence?: number
  /** The file name to download/save as (unique within the reply); derived from
   *  the HTML title when absent. */
  filename?: string
  /** Persisted messages: the server preview endpoint for this block. Absent for
   *  content the server does not have (shown via srcdoc, scripts inert). */
  serverUrl?: string
  /** The code view of the same source, shown under the toolbar when "Code"
   *  is picked (the rendered preview is the default). */
  children?: ReactNode
}) {
  // The server preview is an <iframe src> / window.open of an API URL, which
  // cannot carry the Teams bearer header: inside Teams the inert srcdoc render
  // of the same HTML is used instead, with a pointer to the browser.
  const inTeams = isTeamsMode()
  const serverUrl = inTeams ? undefined : serverEndpoint
  // Opens on the rendered page; the source is one click away under "Code".
  const [view, setView] = useState<'preview' | 'code'>('preview')
  const filename = suggestedName ?? deliverableFilename(html)
  const edit = useFileEdit()
  const canEdit = !!conversationId && messageIndex !== undefined && fence !== undefined

  const openInTab = () => {
    if (serverUrl) {
      // The server sets a sandbox CSP on this response; no blob, no app origin.
      window.open(serverUrl, '_blank', 'noopener,noreferrer')
      return
    }
    // Not persisted: a blob of the WRAPPER page, never of the deliverable itself.
    const url = URL.createObjectURL(new Blob([buildWrapperPage(html, filename)], { type: 'text/html' }))
    window.open(url, '_blank', 'noopener,noreferrer')
    window.setTimeout(() => URL.revokeObjectURL(url), 60_000)
  }

  const download = () => {
    const url = URL.createObjectURL(new Blob([html], { type: 'text/html' }))
    const a = document.createElement('a')
    a.href = url
    a.download = filename
    document.body.appendChild(a)
    a.click()
    a.remove()
    window.setTimeout(() => URL.revokeObjectURL(url), 10_000)
  }

  return (
    <div className="html-preview">
      <div className="html-preview-bar">
        <span className="html-preview-label">HTML</span>
        <span className="html-preview-tabs" role="group" aria-label="Show">
          <button type="button" aria-pressed={view === 'preview'} onClick={() => setView('preview')}>
            Preview
          </button>
          <button type="button" aria-pressed={view === 'code'} onClick={() => setView('code')}>
            Code
          </button>
        </span>
        <button type="button" onClick={openInTab}>
          Open in new tab
        </button>
        <button type="button" onClick={download}>
          Download .html
        </button>
        {conversationId && messageIndex !== undefined && (
          <SaveToFolder
            filename={filename}
            conversationId={conversationId}
            messageIndex={messageIndex}
            fence={fence}
            block={block ?? null}
          />
        )}
        {canEdit && <EditButton onClick={edit.start} disabled={edit.editing} />}
        <EditSavedNote saved={edit.saved} />
      </div>
      <div className="html-preview-status" role="note">
        Preview of model-generated content. Don&apos;t enter passwords or personal details into it.
      </div>
      {edit.editing && canEdit && (
        <FileEditor
          filename={filename}
          initialText={html}
          conversationId={conversationId}
          messageIndex={messageIndex}
          fence={fence}
          onClose={edit.close}
          onSaved={edit.onSaved}
        />
      )}
      {!edit.editing && view === 'preview' &&
        (serverUrl ? (
          <iframe
            className="html-preview-frame"
            title="HTML preview"
            sandbox={HTML_SANDBOX}
            src={serverUrl}
            loading="lazy"
          />
        ) : (
          <>
            <iframe
              className="html-preview-frame"
              title="HTML preview"
              sandbox={HTML_SANDBOX}
              srcDoc={html}
              loading="lazy"
            />
            {inTeams && serverEndpoint ? (
              <BrowserOnlyNote what="Interactive parts do not run in Teams" />
            ) : (
              conversationId && (
                <div className="html-preview-status">Interactive parts run once the reply is saved.</div>
              )
            )}
          </>
        ))}
      {!edit.editing && view === 'code' && children}
    </div>
  )
}
