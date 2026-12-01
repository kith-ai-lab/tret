/** Pure helpers for the file-like blocks of a chat reply (no React, no CSS, so
 *  `npm test` can import them). The fence rules mirror MarkdownDoc.tsx's
 *  renderer and the backend's `api/chat_preview.py::fenced_blocks`: all three
 *  must index fenced blocks identically, because a save addresses a block by
 *  its index among ALL fences of the message. */
import type { ChatMessage } from '../../api/client'

/** A reply that is itself a whole HTML document (not prose around a fence). */
export function isFullHtmlDocument(source: string): boolean {
  return /^\s*(<!doctype\s+html[^>]*>|<html[\s>])/i.test(source)
}

export interface SaveFormat {
  /** File extension without the dot. */
  ext: string
  /** Toolbar label. */
  label: string
  mime: string
}

const HTML_FORMAT: SaveFormat = { ext: 'html', label: 'HTML', mime: 'text/html' }
const MD_FORMAT: SaveFormat = { ext: 'md', label: 'Markdown', mime: 'text/markdown' }
const TXT_FORMAT: SaveFormat = { ext: 'txt', label: 'Text', mime: 'text/plain' }

const FORMATS: Record<string, SaveFormat> = {
  html: HTML_FORMAT,
  htm: HTML_FORMAT,
  md: MD_FORMAT,
  markdown: MD_FORMAT,
  csv: { ext: 'csv', label: 'CSV', mime: 'text/csv' },
  json: { ext: 'json', label: 'JSON', mime: 'application/json' },
  txt: TXT_FORMAT,
  text: TXT_FORMAT,
}

/** The save format of a fence language, or null for a plain code block. */
export function saveFormat(lang: string): SaveFormat | null {
  return FORMATS[lang.toLowerCase()] ?? null
}

/** The file formats that get the plain (non-HTML) toolbar. */
export function isPlainFormat(format: SaveFormat | null): format is SaveFormat {
  return format !== null && format.ext !== 'html'
}

export interface FenceBlock {
  /** 0-based among all fences of the text. */
  index: number
  lang: string
  body: string
}

const FENCE_OPEN = /^\s*```+\s*([\w+-]*)\s*$/
const FENCE_CLOSE = /^\s*```+\s*$/

/** Every fenced block of `source`, in order. A whole-HTML reply is one html fence. */
export function scanFences(source: string): FenceBlock[] {
  if (isFullHtmlDocument(source)) return [{ index: 0, lang: 'html', body: source.trim() }]
  const lines = source.replace(/\r\n?/g, '\n').split('\n')
  const out: FenceBlock[] = []
  for (let i = 0; i < lines.length; i++) {
    const m = FENCE_OPEN.exec(lines[i].trimEnd())
    if (!m) continue
    const body: string[] = []
    i++
    while (i < lines.length && !FENCE_CLOSE.test(lines[i].trimEnd())) {
      body.push(lines[i])
      i++
    }
    out.push({ index: out.length, lang: m[1].toLowerCase(), body: body.join('\n') })
  }
  return out
}

export function slugify(text: string, max = 60): string {
  return text
    .replace(/[`*_[\]()]/g, '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, max)
    .replace(/-+$/g, '')
}

/** The <title> of an HTML document, slugged ('' when there is none). */
export function htmlTitleSlug(html: string): string {
  return slugify(/<title[^>]*>([^<]{1,80})<\/title>/i.exec(html)?.[1]?.trim() ?? '')
}

/** Slug of the first markdown heading outside code fences ('' when none). */
export function firstHeadingSlug(markdown: string): string {
  let inFence = false
  for (const raw of markdown.replace(/\r\n?/g, '\n').split('\n')) {
    const line = raw.trimEnd()
    if (FENCE_OPEN.test(line) || FENCE_CLOSE.test(line)) {
      inFence = !inFence
      continue
    }
    if (inFence) continue
    const m = /^#{1,4}\s+(.*)$/.exec(line)
    if (m) {
      const slug = slugify(m[1])
      if (slug) return slug
    }
  }
  return ''
}

export interface SaveableBlock {
  /** Index among all fences: what the server's `fence` field takes. */
  fence: number
  format: SaveFormat
  /** Suggested file name, extension included, unique within the reply. */
  filename: string
  text: string
}

/** The saveable blocks of a reply with their file names: the HTML title (HTML)
 *  or the block's own first heading (markdown), else the reply's first heading,
 *  else "deliverable". A name used twice in one reply gets "-2", "-3", ... */
export function saveableBlocks(source: string): SaveableBlock[] {
  const replySlug = firstHeadingSlug(source)
  const used = new Map<string, number>()
  const out: SaveableBlock[] = []
  for (const f of scanFences(source)) {
    const format = saveFormat(f.lang)
    if (!format) continue
    const own = format.ext === 'html' ? htmlTitleSlug(f.body) : format.ext === 'md' ? firstHeadingSlug(f.body) : ''
    const stem = own || replySlug || 'deliverable'
    const key = `${stem}.${format.ext}`
    const n = (used.get(key) ?? 0) + 1
    used.set(key, n)
    out.push({
      fence: f.index,
      format,
      filename: n === 1 ? key : `${stem}-${n}.${format.ext}`,
      text: f.body,
    })
  }
  return out
}

/** One reply as the member sees it: the first assistant message plus the
 *  continuation replies joined to it. */
export interface DisplayTurn {
  /** Index of the FIRST message in the conversation (what preview/save address). */
  index: number
  message: ChatMessage
  /** The first message, then each continuation reply, in order. */
  parts: ChatMessage[]
}

export type ThreadItem =
  | { kind: 'user'; index: number; message: ChatMessage }
  | ({ kind: 'assistant' } & DisplayTurn)

/** Thread items for rendering: a continuation user message is hidden, and a
 *  continuation assistant message joins the assistant reply before it. */
export function threadItems(messages: ChatMessage[]): ThreadItem[] {
  const items: ThreadItem[] = []
  messages.forEach((m, index) => {
    if (m.role === 'user') {
      if (!m.continuation) items.push({ kind: 'user', index, message: m })
      return
    }
    const prev = items[items.length - 1]
    if (m.continuation && prev && prev.kind === 'assistant') {
      prev.parts.push(m)
      return
    }
    items.push({ kind: 'assistant', index, message: m, parts: [m] })
  })
  return items
}

/** The joined text of a reply: the same join the server uses (`message_text`). */
export function joinedContent(parts: ChatMessage[]): string {
  return parts.map((p) => p.content ?? '').join('')
}
