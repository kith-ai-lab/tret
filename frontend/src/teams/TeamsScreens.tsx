import { Wordmark } from '../components/shared/Wordmark'

/** Full-screen notice used when the Teams sign-in fails or the session ends. */
export function TeamsErrorScreen({ message, title }: { message: string; title?: string }) {
  return (
    <div className="login-wrap">
      <div className="login-card">
        <div className="sidebar-brand" style={{ padding: '0 0 6px' }}>
          <Wordmark size={26} />
        </div>
        <div className="mono-label" style={{ marginBottom: 8 }}>
          {title ?? 'Could not sign in'}
        </div>
        <div className="error-text" style={{ marginBottom: 14 }}>
          {message}
        </div>
        <button
          type="button"
          className="btn btn-primary"
          style={{ width: '100%' }}
          onClick={() => window.location.reload()}
        >
          Retry
        </button>
      </div>
    </div>
  )
}
