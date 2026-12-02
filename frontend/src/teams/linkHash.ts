/** Parse the URL fragment Microsoft redirects the link popup back with:
 *  `#id_token=…&state=…` on success or `#error=…&error_description=…`.
 *  Pure, so it is unit-tested. Never log what it returns. */
export type LinkHash =
  | { kind: 'token'; idToken: string; state: string }
  | { kind: 'error'; error: string; description: string }
  | { kind: 'none' }

export function parseLinkHash(hash: string): LinkHash {
  const params = new URLSearchParams(hash.startsWith('#') ? hash.slice(1) : hash)
  const error = params.get('error')
  if (error) return { kind: 'error', error, description: params.get('error_description') ?? '' }
  const idToken = params.get('id_token')
  const state = params.get('state')
  if (idToken && state) return { kind: 'token', idToken, state }
  return { kind: 'none' }
}
