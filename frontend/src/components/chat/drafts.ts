/** Pure helpers for the files Tret drafted in a reply (no React, so `npm test`
 *  can import them). */
import type { ChatDraftedFile, ChatMessage } from '../../api/client'

export interface DraftGroup {
  /** The newest draft of this file name (the one shown as a card). */
  latest: ChatDraftedFile
  /** Older drafts of the same name, oldest first. */
  earlier: ChatDraftedFile[]
}

/** The drafts of a reply (first message plus its continuation parts), one group
 *  per file name in order of first appearance. */
export function groupDrafts(parts: Pick<ChatMessage, 'drafted_files'>[]): DraftGroup[] {
  const byName = new Map<string, ChatDraftedFile[]>()
  for (const part of parts) {
    for (const d of part.drafted_files ?? []) {
      const list = byName.get(d.filename) ?? []
      if (!list.some((x) => x.document_id === d.document_id)) list.push(d)
      byName.set(d.filename, list)
    }
  }
  const out: DraftGroup[] = []
  for (const list of byName.values()) {
    const sorted = [...list].sort((a, b) => a.draft_version - b.draft_version)
    const live = sorted.filter((d) => !d.superseded)
    const latest = live.length ? live[live.length - 1] : sorted[sorted.length - 1]
    out.push({ latest, earlier: sorted.filter((d) => d.document_id !== latest.document_id) })
  }
  return out
}

/** "12 KB", "1.4 MB", "300 B". */
export function formatSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return ''
  if (bytes < 1024) return `${Math.round(bytes)} B`
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

/** Word, PowerPoint and Excel files the engine made from a draft: bytes, never text. */
const OFFICE_KINDS: Record<string, string> = {
  docx: 'Word document',
  pptx: 'PowerPoint deck',
  xlsx: 'Excel workbook',
}

/** "Word document" etc. for a binary Office file name, or null for any other file. */
export function officeKindLabel(filename: string): string | null {
  const ext = /\.([A-Za-z0-9]+)$/.exec(filename)?.[1]?.toLowerCase() ?? ''
  return OFFICE_KINDS[ext] ?? null
}

export type DraftKind = 'html' | 'markdown' | 'text'

export function draftKind(filename: string): DraftKind {
  const ext = /\.([A-Za-z0-9]+)$/.exec(filename)?.[1]?.toLowerCase() ?? ''
  if (ext === 'html' || ext === 'htm') return 'html'
  if (ext === 'md' || ext === 'markdown') return 'markdown'
  return 'text'
}

/** A MIME type for the Download blob, from the file name. */
export function draftMime(filename: string, contentType: string | null): string {
  switch (draftKind(filename)) {
    case 'html':
      return 'text/html'
    case 'markdown':
      return 'text/markdown'
    default:
      return contentType && !/^text\/html/i.test(contentType) ? contentType : 'text/plain'
  }
}
