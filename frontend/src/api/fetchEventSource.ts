/** `EventSource` look-alike built on `fetch`, for Teams mode only.
 *
 *  `EventSource` cannot send an `Authorization` header, and inside a Teams tab
 *  (a cross-site iframe) the session cookie is withheld, so the run stream there
 *  is read with `fetch` + `ReadableStream` instead. It implements just the part
 *  of the interface `useRunStream` uses and mirrors EventSource's behaviour:
 *
 *  - `open` on a 200 response; each named frame is dispatched as a MessageEvent
 *    with a string `data`; a server frame named `error` reaches `error`
 *    listeners WITH `data`.
 *  - A transport failure or stream end dispatches `error` WITHOUT `data`, then
 *    reconnects after ~3 s (with `Last-Event-ID` when an id was seen) while the
 *    consumer has not closed it.
 *  - A non-200 response sets `readyState` to CLOSED and dispatches `error`
 *    without data. A 401 first tries one session refresh and reconnects.
 *  - `close()` aborts the request and stops reconnecting. */

import { authHeaders, isSameOriginRequest, isTeamsMode, refreshTeamsSession } from '../teams/session'
import { createSseParser } from './sseParser'

/** What `useRunStream` needs from either an `EventSource` or a `FetchEventSource`. */
export interface RunEventSource {
  readonly readyState: number
  readonly CLOSED: number
  addEventListener(type: string, listener: (event: Event) => void): void
  close(): void
}

const RECONNECT_MS = 3000

export class FetchEventSource implements RunEventSource {
  static readonly CONNECTING = 0
  static readonly OPEN = 1
  static readonly CLOSED = 2
  readonly CONNECTING = 0
  readonly OPEN = 1
  readonly CLOSED = 2

  readyState = 0
  readonly url: string
  private listeners = new Map<string, Set<(event: Event) => void>>()
  private controller: AbortController | null = null
  private timer: ReturnType<typeof setTimeout> | null = null
  private lastEventId = ''
  private triedRefresh = false

  constructor(url: string) {
    this.url = url
    void this.connect()
  }

  addEventListener(type: string, listener: (event: Event) => void): void {
    let set = this.listeners.get(type)
    if (!set) this.listeners.set(type, (set = new Set()))
    set.add(listener)
  }

  close(): void {
    this.readyState = FetchEventSource.CLOSED
    if (this.timer) clearTimeout(this.timer)
    this.timer = null
    this.controller?.abort()
    this.controller = null
  }

  private closed(): boolean {
    return this.readyState === FetchEventSource.CLOSED
  }

  private dispatch(event: Event): void {
    for (const listener of [...(this.listeners.get(event.type) ?? [])]) {
      try {
        listener(event)
      } catch (err) {
        console.error(err)
      }
    }
  }

  private async connect(): Promise<void> {
    if (this.closed()) return
    this.readyState = FetchEventSource.CONNECTING
    const controller = new AbortController()
    this.controller = controller
    try {
      // Same guard as teamsFetch: the bearer goes only to this page's own origin.
      const sameOrigin = isSameOriginRequest(this.url, globalThis.location?.href ?? '')
      const headers: Record<string, string> = { Accept: 'text/event-stream', ...(sameOrigin ? authHeaders() : {}) }
      if (this.lastEventId) headers['Last-Event-ID'] = this.lastEventId
      const res = await fetch(this.url, {
        headers,
        credentials: 'include',
        cache: 'no-store',
        signal: controller.signal,
      })
      if (this.closed()) return
      if (res.status === 401 && sameOrigin && isTeamsMode() && !this.triedRefresh) {
        this.triedRefresh = true
        res.body?.cancel().catch(() => undefined)
        if (await refreshTeamsSession()) {
          if (!this.closed()) void this.connect()
          return
        }
        if (this.closed()) return
      }
      if (!res.ok || !res.body) {
        // Not a stream: give up like EventSource does on a bad status.
        this.readyState = FetchEventSource.CLOSED
        this.dispatch(new Event('error'))
        return
      }
      this.triedRefresh = false
      this.readyState = FetchEventSource.OPEN
      this.dispatch(new Event('open'))
      if (this.closed()) return

      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      const parser = createSseParser()
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        for (const frame of parser.feed(decoder.decode(value, { stream: true }))) {
          this.lastEventId = frame.id
          this.dispatch(new MessageEvent(frame.event, { data: frame.data, lastEventId: frame.id }))
          if (this.closed()) {
            controller.abort()
            return
          }
        }
      }
    } catch {
      if (this.closed()) return
    }
    // Stream ended or the transport failed: report it (no data), then retry.
    if (this.closed()) return
    this.readyState = FetchEventSource.CONNECTING
    this.dispatch(new Event('error'))
    if (this.closed()) return
    this.timer = setTimeout(() => {
      this.timer = null
      void this.connect()
    }, RECONNECT_MS)
  }
}

/** The run stream's transport: the native `EventSource` normally, the
 *  fetch-based one inside a Teams tab. */
export function openRunEventSource(url: string): RunEventSource {
  return isTeamsMode() ? new FetchEventSource(url) : new EventSource(url)
}
