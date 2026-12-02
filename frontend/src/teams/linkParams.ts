/** Pure helpers for the Teams account-link popup's query string and error text.
 *  No imports, so they are unit-tested directly. */

const GUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

export function isGuid(value: unknown): value is string {
  return typeof value === 'string' && GUID.test(value)
}

export interface LinkHints {
  loginHint?: string
  /** Expected Microsoft account (Entra tenant + object id): both or neither. */
  tenantId?: string
  objectId?: string
}

/** Keep the tenant/object pair only when both are GUID-shaped. */
export function cleanLinkHints(raw: { loginHint?: unknown; tenantId?: unknown; objectId?: unknown }): LinkHints {
  const out: LinkHints = {}
  if (typeof raw.loginHint === 'string' && raw.loginHint) out.loginHint = raw.loginHint
  if (isGuid(raw.tenantId) && isGuid(raw.objectId)) {
    out.tenantId = raw.tenantId
    out.objectId = raw.objectId
  }
  return out
}

/** The query string (with leading `?`, or '') the tab puts on the popup URL. */
export function linkPopupQuery(hints: LinkHints): string {
  const params = new URLSearchParams()
  if (hints.loginHint) params.set('login_hint', hints.loginHint)
  if (hints.tenantId && hints.objectId) {
    params.set('tid', hints.tenantId)
    params.set('oid', hints.objectId)
  }
  const q = params.toString()
  return q ? `?${q}` : ''
}

/** What the popup passes on to `/link/start`, read back from its query string. */
export function hintsFromSearch(search: string): LinkHints {
  const p = new URLSearchParams(search)
  return cleanLinkHints({ loginHint: p.get('login_hint'), tenantId: p.get('tid'), objectId: p.get('oid') })
}

/** A Microsoft `error` code made safe to show: letters, digits and underscores
 *  only, at most 64 characters ('' when nothing is left). */
export function sanitizeErrorCode(code: string): string {
  return code.replace(/[^A-Za-z0-9_]/g, '').slice(0, 64)
}
