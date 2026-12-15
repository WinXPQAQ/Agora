import { transport, type DualLinkEndpoints } from './transport'
import type {
  Agent,
  Attachment,
  AuthStatus,
  Channel,
  Decision,
  HermesStatus,
  MemoryFile,
  Message,
  NotificationConfig,
  NotificationLog,
  PasskeyItem,
  ProjectMemory,
  QuotaSnapshot,
  Rhythm,
  SearchResult,
  SharedFilePayload,
  SystemState,
  Topic,
} from './types'

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const base = transport.getActiveBaseForRequest(path)
  const run = async (targetBase: string) => {
    const authHeaders = transport.getAuthHeaders(targetBase)
    return fetch(`${targetBase}${path}`, {
      credentials: 'include',
      ...init,
      headers: {
        ...(init?.body && !(init.body instanceof FormData) ? { 'Content-Type': 'application/json' } : {}),
        ...authHeaders,
        ...(init?.headers || {}),
      },
    })
  }

  let res: Response
  try {
    res = await run(base)
  } catch (networkErr) {
    if (base) {
      // IPv6 dropped mid-session -> seamless failover to Tailscale
      transport.fallbackToTailscale()
      res = await run('')
    } else {
      throw networkErr
    }
  }

  if (!res.ok) {
    let msg = `HTTP ${res.status}`
    try {
      const data = await res.json()
      if (data?.detail) msg = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)
    } catch {
      // ignore
    }
    const err: any = new Error(msg)
    err.status = res.status
    throw err
  }
  return res.json()
}

// Base64URL helpers for WebAuthn Passkeys
function b64uToBuf(b64u: string): ArrayBuffer {
  const pad = '='.repeat((4 - (b64u.length % 4)) % 4)
  const b64 = (b64u + pad).replace(/-/g, '+').replace(/_/g, '/')
  const bin = atob(b64)
  const arr = new Uint8Array(bin.length)
  for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i)
  return arr.buffer
}

function bufToB64u(buf: ArrayBuffer): string {
  const bytes = new Uint8Array(buf)
  let bin = ''
  for (let i = 0; i < bytes.byteLength; i++) bin += String.fromCharCode(bytes[i])
  return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

export const api = {
  // Auth
  authStatus: () => req<AuthStatus>('/api/auth/status'),
  authSetup: (username: string, password: string) =>
    req<AuthStatus>('/api/auth/setup', { method: 'POST', body: JSON.stringify({ username, password }) }),
  authLogin: (password: string) =>
    req<AuthStatus>('/api/auth/login', { method: 'POST', body: JSON.stringify({ password }) }),
  authLogout: async () => {
    const r = await req<{ ok: boolean }>('/api/auth/logout', { method: 'POST' })
    transport.clearSessionToken()
    return r
  },
  getTransportToken: () => req<{ session_token: string }>('/api/auth/transport-token'),
  getDualLinkEndpoints: () => req<DualLinkEndpoints>('/api/system/endpoints'),
  listPasskeys: () => req<PasskeyItem[]>('/api/auth/passkeys'),
  deletePasskey: (id: string) => req<{ ok: boolean }>(`/api/auth/passkeys/${encodeURIComponent(id)}`, { method: 'DELETE' }),

  async registerPasskey(label: string): Promise<{ ok: boolean; id: string }> {
    const opts = await req<any>('/api/auth/passkey/register/options', { method: 'POST' })
    const publicKey: PublicKeyCredentialCreationOptions = {
      ...opts,
      challenge: b64uToBuf(opts.challenge),
      user: {
        ...opts.user,
        id: b64uToBuf(opts.user.id),
      },
      excludeCredentials: (opts.excludeCredentials || []).map((c: any) => ({
        ...c,
        id: b64uToBuf(c.id),
      })),
    }
    const cred = (await navigator.credentials.create({ publicKey })) as PublicKeyCredential | null
    if (!cred) throw new Error('Passkey registration cancelled')
    const resp = cred.response as AuthenticatorAttestationResponse
    const payload = {
      id: cred.id,
      rawId: bufToB64u(cred.rawId),
      type: cred.type,
      response: {
        clientDataJSON: bufToB64u(resp.clientDataJSON),
        attestationObject: bufToB64u(resp.attestationObject),
        transports: typeof resp.getTransports === 'function' ? resp.getTransports() : [],
      },
    }
    return req('/api/auth/passkey/register/verify', {
      method: 'POST',
      body: JSON.stringify({ credential: payload, label }),
    })
  },

  async loginWithPasskey(): Promise<AuthStatus> {
    const opts = await req<any>('/api/auth/passkey/login/options', { method: 'POST' })
    const publicKey: PublicKeyCredentialRequestOptions = {
      ...opts,
      challenge: b64uToBuf(opts.challenge),
      allowCredentials: (opts.allowCredentials || []).map((c: any) => ({
        ...c,
        id: b64uToBuf(c.id),
      })),
    }
    const cred = (await navigator.credentials.get({ publicKey })) as PublicKeyCredential | null
    if (!cred) throw new Error('Passkey login cancelled')
    const resp = cred.response as AuthenticatorAssertionResponse
    const payload = {
      id: cred.id,
      rawId: bufToB64u(cred.rawId),
      type: cred.type,
      response: {
        clientDataJSON: bufToB64u(resp.clientDataJSON),
        authenticatorData: bufToB64u(resp.authenticatorData),
        signature: bufToB64u(resp.signature),
        userHandle: resp.userHandle ? bufToB64u(resp.userHandle) : null,
      },
    }
    return req<AuthStatus>('/api/auth/passkey/login/verify', {
      method: 'POST',
      body: JSON.stringify({ credential: payload }),
    })
  },

  // System & Agents
  systemState: () => req<SystemState>('/api/system/state'),
  setGlobalPause: (paused: boolean) =>
    req<{ global_paused: boolean }>('/api/system/pause', { method: 'POST', body: JSON.stringify({ paused }) }),
  setRuntimeMode: (mode: 'sandbox' | 'live') =>
    req<{ runtime_mode: 'sandbox' | 'live' }>('/api/system/runtime-mode', { method: 'POST', body: JSON.stringify({ mode }) }),
  listAgents: () => req<Agent[]>('/api/agents'),
  hireAgent: (body: {
    id?: string
    name: string
    role_title: string
    avatar_color?: string
    avatar_url?: string
    avatar_description?: string
    provider: string
    model?: string
    runtime_mode?: string
    container_name?: string
    cwd?: string
    persona: string
    can_submit_decision?: boolean
    reports_to?: string
  }) => req<Agent & { api_token?: string }>('/api/agents', { method: 'POST', body: JSON.stringify(body) }),
  async uploadAvatar(file: File) {
    const form = new FormData()
    form.append('file', file)
    return req<{ avatar_url: string }>('/api/avatars', { method: 'POST', body: form })
  },
  updateAgent: (agentId: string, body: Partial<Pick<Agent, 'avatar_url' | 'avatar_description' | 'can_submit_decision' | 'reports_to'>>) =>
    req<Agent>(`/api/agents/${encodeURIComponent(agentId)}`, { method: 'PATCH', body: JSON.stringify(body) }),
  interruptAgent: (agentId: string) =>
    req<{ ok: boolean; interrupted: boolean }>(`/api/agents/${encodeURIComponent(agentId)}/interrupt`, { method: 'POST' }),
  steerAgent: (agentId: string, topicId: number, content: string) =>
    req<{ ok: boolean }>(`/api/agents/${encodeURIComponent(agentId)}/steer`, {
      method: 'POST',
      body: JSON.stringify({ topic_id: topicId, content }),
    }),

  // Channels & Topics
  listChannels: () => req<Channel[]>('/api/channels'),
  createChannel: (body: { slug: string; name: string; description: string; kind: 'group' | 'public' | 'quiet_sync' }) =>
    req<Channel>('/api/channels', { method: 'POST', body: JSON.stringify(body) }),
  getChannelStream: (channelId: number, opts?: { limit?: number; before_id?: number }) => {
    const params = new URLSearchParams({ mark_read: 'false' })
    if (opts?.limit) params.set('limit', String(opts.limit))
    if (opts?.before_id) params.set('before_id', String(opts.before_id))
    const qs = params.toString()
    return req<{
      channel: Channel
      topic: Topic
      messages: Message[]
      history_topics: Topic[]
      has_more?: boolean
      oldest_id?: number | null
      total_messages?: number
    }>(`/api/channels/${channelId}/stream${qs ? `?${qs}` : ''}`)
  },
  listTopics: (channelId: number) => req<Topic[]>(`/api/channels/${channelId}/topics`),
  createTopic: (channelId: number, body: { title: string; content: string; attachments?: Attachment[]; mentions?: string[] }) =>
    req<{ topic: Topic; message: Message }>(`/api/channels/${channelId}/topics`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  getTopic: (topicId: number, opts?: { limit?: number; before_id?: number }) => {
    const params = new URLSearchParams({ mark_read: 'false' })
    if (opts?.limit) params.set('limit', String(opts.limit))
    if (opts?.before_id) params.set('before_id', String(opts.before_id))
    const qs = params.toString()
    return req<{
      topic: Topic
      channel: Channel
      messages: Message[]
      has_more?: boolean
      oldest_id?: number | null
      total_messages?: number
    }>(`/api/topics/${topicId}${qs ? `?${qs}` : ''}`)
  },
  getTopicMessages: (topicId: number, opts?: { limit?: number; before_id?: number }) => {
    const params = new URLSearchParams()
    if (opts?.limit) params.set('limit', String(opts.limit))
    if (opts?.before_id) params.set('before_id', String(opts.before_id))
    const qs = params.toString()
    return req<{
      topic_id: number
      messages: Message[]
      has_more: boolean
      oldest_id: number | null
      total_messages: number
    }>(`/api/topics/${topicId}/messages${qs ? `?${qs}` : ''}`)
  },
  compactTopic: (topicId: number) =>
    req<{ topic: Topic; summary: string; compressed_count: number }>(`/api/topics/${topicId}/compact`, {
      method: 'POST',
    }),
  markChannelRead: (channelId: number) => req<Channel>(`/api/channels/${channelId}/read`, { method: 'POST' }),
  markTopicRead: (topicId: number, throughMessageId?: number) => {
    const params = new URLSearchParams({ include_channel: 'true' })
    if (throughMessageId !== undefined) params.set('through_message_id', String(throughMessageId))
    return req<{ ok: boolean; topic_id: number; channel?: Channel }>(`/api/topics/${topicId}/read?${params}`, { method: 'POST' })
  },
  getWatchdog: () => req<any>('/api/system/watchdog'),
  runWatchdog: () => req<any>('/api/system/watchdog/run', { method: 'POST' }),
  getQuotas: () => req<QuotaSnapshot>('/api/system/quotas'),
  refreshQuotas: () => req<QuotaSnapshot>('/api/system/quotas/refresh', { method: 'POST' }),
  getHermesStatus: () => req<HermesStatus>('/api/system/hermes/status'),
  startHermesGoogleAuth: () =>
    req<{ ok: boolean; auth_url: string; redirect_uri: string }>('/api/system/hermes/auth/start', {
      method: 'POST',
    }),
  completeHermesGoogleAuth: (callback_url: string) =>
    req<{ ok: boolean; email: string; status: HermesStatus }>('/api/system/hermes/auth/complete', {
      method: 'POST',
      body: JSON.stringify({ callback_url }),
    }),
  switchMasterProvider: (provider: 'agy' | 'hermes', model?: string) =>
    req<HermesStatus>('/api/system/hermes/switch-master', {
      method: 'POST',
      body: JSON.stringify({ provider, ...(model ? { model } : {}) }),
    }),
  patchTopic: (topicId: number, body: { title?: string; status?: 'open' | 'resolved' | 'archived' }) =>
    req<Topic>(`/api/topics/${topicId}`, { method: 'PATCH', body: JSON.stringify(body) }),
  rolloverTopic: (project: string, topicId: number, title: string) =>
    req<{ created: boolean; old_topic: Topic; new_topic: Topic }>(`/api/projects/${encodeURIComponent(project)}/rollover`, {
      method: 'POST', body: JSON.stringify({ topic_id: topicId, title }),
    }),
  postMessage: (
    topicId: number,
    body: { content: string; attachments?: Attachment[]; mentions?: string[]; steer?: boolean; reply_to_message_id?: number | null }
  ) =>
    req<Message>(`/api/topics/${topicId}/messages`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  toggleReaction: (messageId: number, emoji: string) =>
    req<Message>(`/api/messages/${messageId}/reactions`, {
      method: 'POST',
      body: JSON.stringify({ emoji }),
    }),
  deferTopic: (topicId: number, target_agent_id: string, note: string) =>
    req<{ ok: boolean; message: Message }>(`/api/topics/${topicId}/defer`, {
      method: 'POST',
      body: JSON.stringify({ target_agent_id, note }),
    }),

  // Decisions, Search & Upload
  listDecisions: (status: 'pending' | 'all' = 'all') => req<Decision[]>(`/api/decisions?status=${status}`),
  resolveDecision: (
    decisionId: number,
    body: { action: 'approve' | 'reject' | 'defer'; note?: string; defer_to_agent_id?: string }
  ) =>
    req<Decision>(`/api/decisions/${decisionId}/resolve`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  search: (q: string, channelId?: number) => {
    const params = new URLSearchParams({ q })
    if (channelId) params.set('channel_id', String(channelId))
    return req<{ results: SearchResult[] }>(`/api/search?${params.toString()}`)
  },
  async uploadFile(file: File): Promise<Attachment> {
    const fd = new FormData()
    fd.append('file', file)
    return req<Attachment>('/api/uploads', { method: 'POST', body: fd })
  },

  // Milestone 2 & 3: Living Memory, Rhythms, Notifications, Legacy Import
  getSharedFile: (relPath: string, signal?: AbortSignal) => {
    const encoded = relPath.split('/').map((seg) => encodeURIComponent(seg)).join('/')
    return req<SharedFilePayload>(`/api/shared-files/${encoded}`, { signal })
  },
  getAgentMemory: (agentId: string) =>
    req<{ agent_id: string; files: MemoryFile[]; projects?: ProjectMemory[] }>(
      `/api/agents/${encodeURIComponent(agentId)}/memory`
    ),
  getProjectMemory: (projectKey: string) =>
    req<ProjectMemory>(`/api/projects/${encodeURIComponent(projectKey)}/memory`),
  saveProjectMemory: (projectKey: string, content: string, baseRevision: number) =>
    req<ProjectMemory>(`/api/projects/${encodeURIComponent(projectKey)}/memory`, {
      method: 'PUT', body: JSON.stringify({ content, base_revision: baseRevision }),
    }),
  saveAgentMemory: (agentId: string, filename: string, content: string) =>
    req<{ ok: boolean; name: string; updated_at: number }>(
      `/api/agents/${encodeURIComponent(agentId)}/memory/${encodeURIComponent(filename)}`,
      { method: 'PUT', body: JSON.stringify({ content }) }
    ),

  listRhythms: () => req<Rhythm[]>('/api/rhythms'),
  createRhythm: (body: {
    name: string
    kind: 'one_on_one' | 'heartbeat' | 'meta_review'
    schedule_type: 'interval' | 'daily'
    interval_minutes?: number
    daily_time_cst?: string
    participants: string[]
    target_channel_id: number
    prompt_template: string
    enabled?: boolean
  }) => req<Rhythm>('/api/rhythms', { method: 'POST', body: JSON.stringify(body) }),
  patchRhythm: (id: number, body: Partial<Rhythm>) =>
    req<Rhythm>(`/api/rhythms/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteRhythm: (id: number) => req<{ ok: boolean }>(`/api/rhythms/${id}`, { method: 'DELETE' }),
  runRhythm: (id: number) => req<{ ok: boolean; topic_id: number; channel_id?: number }>(`/api/rhythms/${id}/run`, { method: 'POST' }),

  getNotificationConfig: () => req<NotificationConfig>('/api/notifications/config'),
  saveNotificationConfig: (body: Partial<NotificationConfig>) =>
    req<NotificationConfig>('/api/notifications/config', { method: 'PUT', body: JSON.stringify(body) }),
  testNotification: () => req<{ ok: boolean; detail: string }>('/api/notifications/test', { method: 'POST' }),
  listNotificationLogs: () => req<NotificationLog[]>('/api/notifications/logs'),

  importLegacySessions: () =>
    req<{ imported: number; agent_ids: string[] }>('/api/system/import-legacy-sessions', { method: 'POST' }),
  latestReleases: () =>
    req<{
      android: {
        available: boolean
        version: string
        filename: string
        size: number
        sha256: string
        updated_at: number | null
        download_url: string
        notes?: string
      }
      mac: { pwa_installable: boolean; tauri_dir: string }
    }>('/api/releases/latest'),
}
