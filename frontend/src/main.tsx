import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { BrowserRouter } from 'react-router-dom'

import App from './App'
import { ConfirmProvider } from './components/shared/ConfirmDialog'
import { ErrorBoundary } from './components/shared/ErrorBoundary'
// Self-hosted fonts: the product's network-isolation doctrine forbids a
// Google Fonts CDN link, so these ship as woff2 assets in the build instead.
import '@fontsource-variable/instrument-sans/wght.css'
import '@fontsource-variable/inter/wght.css'
import '@fontsource-variable/jetbrains-mono/wght.css'
import './theme/global.css'
import './components/chat/delegated-work.css'
import './components/chat/document-pane.css'
// Hosted-build brand layer. Every rule is scoped to <html data-brand="kith-climate">,
// so it is inert in the open-source build.
import './theme/brand-kith-climate.css'
import { BRAND } from './brand'
import { initTeams, teamsInitError } from './teams/bootstrap'
import { TeamsConfig } from './teams/TeamsConfig'
import { TeamsLinkPrompt } from './teams/TeamsLinkPrompt'
import { TeamsErrorScreen } from './teams/TeamsScreens'

if (BRAND === 'kith-climate') {
  document.querySelector('link[rel="icon"]')?.setAttribute('href', '/brands/kith-climate/favicon.svg')
}

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      refetchOnWindowFocus: false,
      staleTime: 15_000,
    },
  },
})

const root = createRoot(document.getElementById('root')!)

function renderApp() {
  root.render(
    <StrictMode>
      <ErrorBoundary>
        <QueryClientProvider client={queryClient}>
          <BrowserRouter>
            <ConfirmProvider>
              <App />
            </ConfirmProvider>
          </BrowserRouter>
        </QueryClientProvider>
      </ErrorBoundary>
    </StrictMode>,
  )
}

// Pages that never run the Teams sign-in: the channel-tab config page makes no
// API calls, and the link popup is a normal first-party window.
const TEAMS_STANDALONE = ['/teams/config', '/teams/link']

async function start() {
  if (window.location.pathname === '/teams/config') {
    root.render(<TeamsConfig />)
    return
  }
  // Resolves at once to 'not-teams' unless the page is framed, so a normal
  // start is not delayed.
  const teams = TEAMS_STANDALONE.includes(window.location.pathname) ? 'not-teams' : await initTeams()
  if (teams === 'needs-link') root.render(<TeamsLinkPrompt onLinked={renderApp} />)
  else if (teams === 'error') root.render(<TeamsErrorScreen message={teamsInitError()} />)
  else renderApp()
}

void start()
