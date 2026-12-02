/** Shown in place of a control that cannot work inside a Microsoft Teams tab
 *  (redirect-based sign-in or checkout, a server-rendered HTML preview). The
 *  link reopens the same page on tret's own origin in a normal browser tab. */
export function BrowserOnlyNote({ what }: { what?: string }) {
  return (
    <div className="fine-print" role="note">
      {what ? `${what}: ` : ''}
      <a href={window.location.href} target="_blank" rel="noopener noreferrer">
        Open tret in your browser to use this
      </a>
      .
    </div>
  )
}
