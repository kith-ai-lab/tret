/** "Use as a source": a member accepts a file Tret saved, so its numbers count
 *  as evidence in later sessions. Backed by /api/accepted-files. */

import { teamsFetch } from '../teams/session'

export interface AcceptedFileState {
  finding_id: string
  accepted: boolean
  accepted_by: string | null
  accepted_at: string | null
}

async function call<T>(path: string, method = 'GET'): Promise<T> {
  const res = await teamsFetch(`/api/accepted-files${path}`, { method, credentials: 'include' })
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`
    try {
      const data: unknown = await res.json()
      if (data && typeof data === 'object' && 'detail' in data) {
        const detail = (data as { detail: unknown }).detail
        message = typeof detail === 'string' ? detail : JSON.stringify(detail)
      }
    } catch {
      /* non-JSON error body */
    }
    throw new Error(message)
  }
  return (await res.json()) as T
}

/** Accepted state of several saved files, keyed by finding id. */
export function getAcceptedStates(findingIds: string[]): Promise<Record<string, AcceptedFileState>> {
  if (findingIds.length === 0) return Promise.resolve({})
  return call(`?finding_ids=${encodeURIComponent(findingIds.join(','))}`)
}

export function setAccepted(findingId: string, accepted: boolean): Promise<AcceptedFileState> {
  return call(`/${encodeURIComponent(findingId)}`, accepted ? 'POST' : 'DELETE')
}
