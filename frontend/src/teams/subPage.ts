/** Deep links from a Teams card open the tab with a `subPageId` (the tret path
 *  to show). It is attacker-influenceable input, so only a few plain in-app
 *  paths are accepted: `/approvals`, `/batches/...`, `/runs/...`, or `/` with a
 *  `?session=` query. The value is normalised with the URL parser first, and
 *  anything the parser would rewrite (dot segments, encoded dots) is refused, so
 *  `/batches/../invite/x` cannot slip through a prefix check. */
export const MAX_SUBPAGE_CHARS = 512

const BASE = 'https://x.invalid'
const ALLOWED = [/^\/approvals(?:[/?]|$)/, /^\/batches\//, /^\/runs\//, /^\/\?session=/]

export function safeSubPagePath(value: unknown): string | null {
  if (typeof value !== 'string' || value.length === 0 || value.length > MAX_SUBPAGE_CHARS) return null
  if (!value.startsWith('/') || value.startsWith('//')) return null
  if (value.includes('\\') || value.includes('://')) return null
  if (value.includes('..') || /%2e/i.test(value)) return null
  // eslint-disable-next-line no-control-regex
  if (/[\u0000-\u001f\u007f]/.test(value)) return null
  let url: URL
  try {
    url = new URL(value, BASE)
  } catch {
    return null
  }
  if (url.origin !== BASE) return null
  const rawPath = value.split(/[?#]/, 1)[0]
  if (url.pathname !== rawPath) return null
  const normal = url.pathname + url.search
  return ALLOWED.some((re) => re.test(normal)) ? normal : null
}
