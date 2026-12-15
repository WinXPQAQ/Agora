export type LinkMode = 'auto' | 'ipv6' | 'tailscale'
export type ActiveLink = 'ipv6' | 'tailscale' | 'local'

export interface DualLinkEndpoints {
  ipv6: string
  ipv6_url: string
  tailscale_url: string
  ntfy_ipv6_url: string
  ntfy_tailscale_url: string
  has_ca_cert: boolean
  updated_at: number | null
}

export interface TransportSnapshot {
  mode: LinkMode
  activeLink: ActiveLink
  activeBase: string
  ipv6Url: string
  tailscaleUrl: string
  ntfyIpv6Url: string
  ntfyTailscaleUrl: string
  hasCaCert: boolean
  ipv6RttMs: number | null
  ipv6Error: string
  probing: boolean
}

const KEY_MODE = 'agora_link_mode'
const KEY_ENDPOINTS = 'agora_dual_endpoints'
const KEY_TOKEN = 'agora_transport_token'

function isLocalHost(): boolean {
  const h = window.location.hostname
  return h === 'localhost' || h === '127.0.0.1' || h === '[::1]' || h === '::1'
}

function isCurrentOriginIpv6(): boolean {
  return window.location.hostname.includes(':')
}

declare global {
  interface Window {
    AgoraNative?: {
      syncSession?: (token: string, ipv6Url: string, tailscaleUrl: string) => void
      clearSession?: () => void
      getAppVersion?: () => string
      installApk?: (downloadUrl: string, sessionToken: string) => void
    }
  }
}

class TransportManager {
  private listeners = new Set<(snap: TransportSnapshot) => void>()
  private token = ''
  private state: TransportSnapshot

  constructor() {
    let savedMode: LinkMode = 'auto'
    let savedEp: Partial<DualLinkEndpoints> = {}
    try {
      const m = localStorage.getItem(KEY_MODE)
      if (m === 'auto' || m === 'ipv6' || m === 'tailscale') savedMode = m
      const rawEp = localStorage.getItem(KEY_ENDPOINTS)
      if (rawEp) savedEp = JSON.parse(rawEp)
      this.token = sessionStorage.getItem(KEY_TOKEN) || ''
    } catch {
      // ignore storage errors
    }

    const initialLink: ActiveLink = isCurrentOriginIpv6()
      ? 'ipv6'
      : isLocalHost()
      ? 'local'
      : 'tailscale'

    this.state = {
      mode: savedMode,
      activeLink: initialLink,
      activeBase: '',
      ipv6Url: savedEp.ipv6_url || '',
      tailscaleUrl: savedEp.tailscale_url || 'https://agora.example.com:8443',
      ntfyIpv6Url: savedEp.ntfy_ipv6_url || '',
      ntfyTailscaleUrl: savedEp.ntfy_tailscale_url || 'https://agora.example.com:10000',
      hasCaCert: !!savedEp.has_ca_cert,
      ipv6RttMs: null,
      ipv6Error: '',
      probing: false,
    }
  }

  getSnapshot(): TransportSnapshot {
    return this.state
  }

  subscribe(fn: (snap: TransportSnapshot) => void): () => void {
    this.listeners.add(fn)
    fn(this.state)
    return () => this.listeners.delete(fn)
  }

  private emit(patch: Partial<TransportSnapshot>) {
    this.state = { ...this.state, ...patch }
    for (const fn of this.listeners) fn(this.state)
  }

  setSessionToken(tok: string) {
    this.token = tok || ''
    try {
      if (this.token) sessionStorage.setItem(KEY_TOKEN, this.token)
      else sessionStorage.removeItem(KEY_TOKEN)
    } catch {
      // ignore
    }
    this.notifyNativeBridge()
  }

  clearSessionToken() {
    this.setSessionToken('')
    try {
      window.AgoraNative?.clearSession?.()
    } catch {
      // ignore
    }
  }

  private notifyNativeBridge() {
    try {
      if (this.token && window.AgoraNative?.syncSession) {
        window.AgoraNative.syncSession(this.token, this.state.ipv6Url, this.state.tailscaleUrl)
      }
    } catch {
      // ignore
    }
  }

  updateEndpoints(ep: DualLinkEndpoints) {
    try {
      localStorage.setItem(KEY_ENDPOINTS, JSON.stringify(ep))
    } catch {
      // ignore
    }
    this.emit({
      ipv6Url: ep.ipv6_url || '',
      tailscaleUrl: ep.tailscale_url || this.state.tailscaleUrl,
      ntfyIpv6Url: ep.ntfy_ipv6_url || '',
      ntfyTailscaleUrl: ep.ntfy_tailscale_url || this.state.ntfyTailscaleUrl,
      hasCaCert: !!ep.has_ca_cert,
    })
    this.notifyNativeBridge()
  }

  async setMode(mode: LinkMode) {
    try {
      localStorage.setItem(KEY_MODE, mode)
    } catch {
      // ignore
    }
    this.emit({ mode })
    await this.probeBestEndpoint()
  }

  async probeBestEndpoint(): Promise<ActiveLink> {
    if (isCurrentOriginIpv6()) {
      this.emit({ activeLink: 'ipv6', activeBase: '', ipv6Error: '', probing: false })
      return 'ipv6'
    }
    if (isLocalHost()) {
      this.emit({ activeLink: 'local', activeBase: '', ipv6Error: '', probing: false })
      return 'local'
    }
    if (this.state.mode === 'tailscale') {
      this.emit({ activeLink: 'tailscale', activeBase: '', ipv6Error: '', probing: false })
      return 'tailscale'
    }
    const target = this.state.ipv6Url
    if (!target) {
      this.emit({ activeLink: 'tailscale', activeBase: '', ipv6Error: '尚未发现宿主机公网 IPv6', probing: false })
      return 'tailscale'
    }

    this.emit({ probing: true })
    const ctrl = new AbortController()
    const timer = setTimeout(() => ctrl.abort(), 1400)
    const t0 = performance.now()
    try {
      const res = await fetch(`${target}/api/health`, {
        method: 'GET',
        mode: 'cors',
        cache: 'no-store',
        signal: ctrl.signal,
      })
      clearTimeout(timer)
      if (res.ok) {
        const rtt = Math.max(1, Math.round(performance.now() - t0))
        this.emit({
          activeLink: 'ipv6',
          activeBase: this.token ? target : '',
          ipv6RttMs: rtt,
          ipv6Error: '',
          probing: false,
        })
        return 'ipv6'
      }
      throw new Error(`HTTP ${res.status}`)
    } catch (err: any) {
      clearTimeout(timer)
      const isAbort = err?.name === 'AbortError'
      this.emit({
        activeLink: 'tailscale',
        activeBase: '',
        ipv6RttMs: null,
        ipv6Error: isAbort ? '当前网络无 IPv6 或超时，已自动切 Tailscale' : 'IPv6 不可达或尚未信任根证书，已自动切 Tailscale',
        probing: false,
      })
      return 'tailscale'
    }
  }

  getSessionToken(): string {
    return this.token
  }

  getActiveBaseForRequest(path: string): string {
    // Auth & Passkey operations stay same-origin so HttpOnly cookies and WebAuthn rp_id match origin
    if (path.startsWith('/api/auth/')) return ''
    if (this.state.activeLink === 'ipv6' && this.state.ipv6Url && !isCurrentOriginIpv6() && this.token) {
      return this.state.ipv6Url
    }
    return ''
  }

  getAuthHeaders(base: string): Record<string, string> {
    if (base && this.token) {
      return { Authorization: `Bearer ${this.token}` }
    }
    return {}
  }

  fallbackToTailscale(reason = 'IPv6 链路波动，已自动切回 Tailscale') {
    if (this.state.activeLink === 'ipv6' && !isCurrentOriginIpv6()) {
      this.emit({
        activeLink: 'tailscale',
        activeBase: '',
        ipv6RttMs: null,
        ipv6Error: reason,
      })
    }
  }

  getWebSocketUrl(): string {
    if (this.state.activeLink === 'ipv6' && this.state.ipv6Url && !isCurrentOriginIpv6() && this.token) {
      const wsBase = this.state.ipv6Url.replace(/^https:/, 'wss:').replace(/^http:/, 'ws:')
      return `${wsBase}/ws?session_token=${encodeURIComponent(this.token)}`
    }
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    return `${proto}//${window.location.host}/ws`
  }

  resolveMediaUrl(url: string): string {
    if (
      !url ||
      !(url.startsWith('/api/uploads/') || url.startsWith('/api/avatars/') || url.startsWith('/api/shared-files/'))
    ) {
      return url
    }
    if (this.state.activeLink === 'ipv6' && this.state.ipv6Url && !isCurrentOriginIpv6() && this.token) {
      const sep = url.includes('?') ? '&' : '?'
      return `${this.state.ipv6Url}${url}${sep}session_token=${encodeURIComponent(this.token)}`
    }
    return url
  }
}

export const transport = new TransportManager()
