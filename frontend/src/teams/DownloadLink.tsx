import { type AnchorHTMLAttributes, type MouseEvent, useState } from 'react'

import { isTeamsMode, teamsFetch } from './session'

function nameFromHeader(disposition: string | null): string | null {
  if (!disposition) return null
  const star = /filename\*\s*=\s*(?:UTF-8'')?([^;]+)/i.exec(disposition)
  if (star?.[1]) {
    try {
      return decodeURIComponent(star[1].trim().replace(/^"|"$/g, ''))
    } catch {
      /* fall through to the plain form */
    }
  }
  const plain = /filename\s*=\s*"?([^";]+)"?/i.exec(disposition)
  return plain?.[1]?.trim() || null
}

function nameFromUrl(href: string): string {
  const [path = '', query = ''] = href.split('?')
  const last = (new URLSearchParams(query).get('path') ?? path).split('/').filter(Boolean).pop()
  return last || 'download'
}

/** `<a href="/api/…" download>` for an API file. A plain link works as-is with
 *  the session cookie; inside a Teams tab there is no cookie and a link cannot
 *  carry the bearer header, so there the click fetches the file with the header
 *  and saves the blob instead. Outside Teams mode it is a plain anchor. */
export function DownloadLink({
  href,
  download,
  onClick,
  children,
  ...rest
}: AnchorHTMLAttributes<HTMLAnchorElement> & { href: string; download?: string | boolean }) {
  const [error, setError] = useState<string | null>(null)

  const handleClick = async (e: MouseEvent<HTMLAnchorElement>) => {
    onClick?.(e)
    if (!isTeamsMode() || e.defaultPrevented) return
    e.preventDefault()
    setError(null)
    try {
      const res = await teamsFetch(href, { credentials: 'include' })
      if (!res.ok) {
        let message = `${res.status} ${res.statusText}`
        try {
          const data: unknown = await res.json()
          const detail = data && typeof data === 'object' ? (data as { detail?: unknown }).detail : undefined
          if (typeof detail === 'string') message = detail
        } catch {
          /* non-JSON error body */
        }
        throw new Error(message)
      }
      const name =
        nameFromHeader(res.headers.get('content-disposition')) ??
        (typeof download === 'string' && download ? download : nameFromUrl(href))
      const objectUrl = URL.createObjectURL(await res.blob())
      const a = document.createElement('a')
      a.href = objectUrl
      a.download = name
      document.body.appendChild(a)
      a.click()
      a.remove()
      window.setTimeout(() => URL.revokeObjectURL(objectUrl), 10_000)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Download failed')
    }
  }

  return (
    <>
      <a {...rest} href={href} download={download} onClick={handleClick}>
        {children}
      </a>
      {error && <span className="error-text"> {error}</span>}
    </>
  )
}
