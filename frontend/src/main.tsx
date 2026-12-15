import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App'
import { AvatarPreviewProvider } from './components/AvatarPreview'
import { SharedFilePreviewProvider } from './components/SharedFilePreview'

if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/sw.js').catch(() => {})
  })
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <AvatarPreviewProvider>
      <SharedFilePreviewProvider>
        <App />
      </SharedFilePreviewProvider>
    </AvatarPreviewProvider>
  </StrictMode>
)
