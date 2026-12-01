/** Member-facing model names (cohort edition). "moonshotai/kimi-k3.1-pro" ->
 *  "Kimi K3.1 Pro". Pure, so `npm test` can import it. */

const ACRONYMS = new Set(['gpt', 'llm', 'glm', 'ai', 'vl', 'moe'])

function prettyToken(token: string): string {
  const lower = token.toLowerCase()
  if (ACRONYMS.has(lower)) return lower.toUpperCase()
  // Version-like: k3, v4, r1, 3.1, 70b, 4o, 3.5 -> upper-case any letter part.
  if (/^[a-z]?\d+(\.\d+)*[a-z]?$/i.test(token)) return token.toUpperCase()
  return lower.charAt(0).toUpperCase() + lower.slice(1)
}

/** Prettify a model id (provider prefix and ":variant" suffix dropped). */
export function prettifyModelId(id: string): string {
  const slash = id.lastIndexOf('/')
  const bare = (slash >= 0 ? id.slice(slash + 1) : id).replace(/:.*$/, '')
  const raw = bare.split(/[-_\s]+/).filter(Boolean)
  // "claude-opus-4-5": two adjacent single digits are one version, "4.5".
  const tokens: string[] = []
  for (let i = 0; i < raw.length; i++) {
    if (/^\d$/.test(raw[i]) && i + 1 < raw.length && /^\d$/.test(raw[i + 1])) {
      tokens.push(`${raw[i]}.${raw[i + 1]}`)
      i++
    } else {
      tokens.push(raw[i])
    }
  }
  return tokens.map(prettyToken).join(' ') || id
}

export interface ModelNameSource {
  id: string
  display_name?: string | null
}

/** The catalog's display name when it has a real one (not just the id again),
 *  else the prettified id. */
export function modelDisplayName(id: string, catalog?: readonly ModelNameSource[]): string {
  const entry = catalog?.find((m) => m.id === id)
  const name = entry?.display_name?.trim()
  if (name && name !== id && !name.includes('/')) return name
  return prettifyModelId(id)
}
