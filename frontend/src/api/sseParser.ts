/** Server-Sent Events wire parser (https://html.spec.whatwg.org/multipage/server-sent-events.html).
 *
 *  Pure and dependency-free, so it is unit-tested directly (tests/sseParser.test.ts)
 *  and shared by `fetchEventSource.ts`. Feed it decoded text in whatever pieces
 *  the network delivers; it returns the frames completed by each piece. A frame
 *  is dispatched by its blank line, so one split across chunks (even between the
 *  CR and LF of a CRLF) comes out whole once the rest arrives. */

export interface SseFrame {
  /** The `event:` field, `message` when the frame has none. */
  event: string
  /** `data:` lines joined with `\n`. */
  data: string
  /** The last `id:` seen on the stream so far ('' when none): what a reconnect
   *  sends as `Last-Event-ID`. */
  id: string
}

export interface SseParser {
  feed(chunk: string): SseFrame[]
  readonly lastEventId: string
}

export function createSseParser(): SseParser {
  let buffer = ''
  let eventType = ''
  let dataLines: string[] = []
  let lastEventId = ''
  let first = true

  const handleLine = (line: string, out: SseFrame[]) => {
    if (line === '') {
      // Blank line: dispatch what accumulated. A frame with no data is dropped.
      if (dataLines.length > 0) {
        out.push({ event: eventType || 'message', data: dataLines.join('\n'), id: lastEventId })
      }
      eventType = ''
      dataLines = []
      return
    }
    if (line.startsWith(':')) return // comment / keepalive
    const colon = line.indexOf(':')
    const field = colon === -1 ? line : line.slice(0, colon)
    let value = colon === -1 ? '' : line.slice(colon + 1)
    if (value.startsWith(' ')) value = value.slice(1)
    if (field === 'event') eventType = value
    else if (field === 'data') dataLines.push(value)
    else if (field === 'id') {
      if (!value.includes('\0')) lastEventId = value
    }
    // `retry` and unknown fields are ignored.
  }

  return {
    get lastEventId() {
      return lastEventId
    },
    feed(chunk: string): SseFrame[] {
      buffer += chunk
      if (first && buffer.length > 0) {
        first = false
        if (buffer.charCodeAt(0) === 0xfeff) buffer = buffer.slice(1)
      }
      const out: SseFrame[] = []
      let start = 0
      let i = 0
      while (i < buffer.length) {
        const ch = buffer[i]
        if (ch !== '\n' && ch !== '\r') {
          i += 1
          continue
        }
        // A CR at the very end may be the first half of a CRLF: wait for more.
        if (ch === '\r' && i === buffer.length - 1) break
        handleLine(buffer.slice(start, i), out)
        i += ch === '\r' && buffer[i + 1] === '\n' ? 2 : 1
        start = i
      }
      buffer = buffer.slice(start)
      return out
    },
  }
}
