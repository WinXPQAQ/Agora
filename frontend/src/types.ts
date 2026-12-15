export interface AuthStatus {
  initialized: boolean
  authenticated: boolean
  username: string
  passkeys_count: number
  app_name: string
}

export interface PasskeyItem {
  id: string
  label: string
  created_at: number
  last_used_at: number | null
}

export interface HostContainer {
  name: string
  status: string
}

export interface SystemState {
  app_name: string
  global_paused: boolean
  runtime_mode: 'sandbox' | 'live'
  host_stats: {
    containers: HostContainer[]
    gpu: {
      available: boolean
      summary: string
    }
  }
}

export type AgentPresence = 'idle' | 'working' | 'waiting' | 'error'

export interface Agent {
  id: string
  name: string
  display_name?: string
  role_title: string
  avatar_color: string
  avatar_url: string
  avatar_description: string
  provider: 'agy' | 'codex' | 'local' | 'remote_worker' | string
  remote_online?: boolean | null
  model: string
  runtime_mode: 'host' | 'docker' | string
  container_name: string
  cwd: string
  persona: string
  can_submit_decision: boolean
  reports_to: string
  presence: AgentPresence
  status: 'idle' | 'working' | 'paused' | 'error' | string
  current_task: string
  started_at: number | null
  active_topic_id: number | null
  session_id: string
  enabled: boolean
  is_sandbox?: boolean
}

export interface Channel {
  id: number
  slug: string
  name: string
  description: string
  kind: 'group' | 'public' | 'quiet_sync' | 'dm' | 'agent_dm'
  project_key: string | null
  dm_agent_id: string | null
  peer_agent_a?: string | null
  peer_agent_b?: string | null
  default_topic_id?: number | null
  unread_count: number
  topic_count: number
  archived: boolean
}

export interface Topic {
  id: number
  channel_id: number
  title: string
  status: 'open' | 'resolved' | 'archived'
  continued_from_topic_id: number | null
  continued_to_topic_id: number | null
  created_by_type: string
  created_by_id: string
  message_count: number
  unread_count?: number
  last_read_at: number | null
  first_unread_id: number | null
  last_message_preview: string
  participants: string[]
  active_agents: string[]
  context_summary?: string
  summary_through_msg_id?: number
  last_activity_at: number
  created_at: number
}

export interface Attachment {
  id: string
  name: string
  url: string
  mime: string
  size: number
}

export interface TraceItem {
  ts: number
  kind: string
  text: string
}

export interface ReplyRef {
  id: number
  sender_name: string
  snippet: string
}

export interface ReactionItem {
  emoji: string
  count: number
  by_boss: boolean
  actors: string[]
}

export interface Message {
  id: number
  topic_id: number
  sender_type: 'boss' | 'agent' | 'system'
  sender_id: string
  sender_name: string
  sender_color: string
  content_md: string
  attachments: Attachment[]
  traces: TraceItem[]
  reply_to?: ReplyRef | null
  reactions?: ReactionItem[]
  status: 'done' | 'streaming' | 'interrupted' | 'error'
  duration_ms: number | null
  created_at: number
  completed_at: number | null
}

export interface Decision {
  id: number
  topic_id: number
  channel_id: number
  agent_id: string
  agent_name: string
  title: string
  summary_md: string
  artifacts: Attachment[]
  preview_url: string
  status: 'pending' | 'approved' | 'rejected' | 'deferred'
  deferred_to_agent_id: string | null
  boss_note: string
  created_at: number
  resolved_at: number | null
}

export interface SearchResult {
  message_id: number
  topic_id: number
  channel_id: number
  channel_name: string
  topic_title: string
  sender_name: string
  snippet: string
  created_at: number
}

export interface WsEnvelope {
  type: string
  payload: any
}

export interface MemoryFile {
  name: string
  scope: 'agent' | 'company'
  content: string
  updated_at: number
}

export interface ProjectMemory {
  project_key: string
  owner_agent_id: string | null
  owner_name: string | null
  revision: number
  content: string
  updated_at: number | null
  soft_limit: number
  hard_limit: number
  exported: boolean
  reminders: { topic_id: number; title: string; milestone: number; message_count: number }[]
}

export type SharedFilePayload =
  | {
      kind: 'image'
      name: string
      rel_path: string
      size: number
      mime: string
      raw_url: string
    }
  | {
      kind: 'markdown' | 'text'
      name: string
      rel_path: string
      size: number
      content: string
      truncated: boolean
      raw_url: string
    }
  | {
      kind: 'binary'
      name: string
      rel_path: string
      size: number
      mime: string
      raw_url: string
    }

export interface Rhythm {
  id: number
  name: string
  kind: 'one_on_one' | 'heartbeat' | 'meta_review'
  schedule_type: 'interval' | 'daily'
  interval_minutes: number
  daily_time_cst: string
  participants: string[]
  target_channel_id: number
  prompt_template: string
  enabled: boolean
  last_run_at: number | null
  last_topic_id: number | null
}

export interface NotificationConfig {
  enabled: boolean
  public_ntfy_url: string
  topic: string
  has_token: boolean
  token: string
  notify_on_decision: boolean
  notify_on_urgent_dm: boolean
  notify_on_error: boolean
  quiet_hours_start: string
  quiet_hours_end: string
  server_reachable: boolean
}

export interface NotificationLog {
  id: number
  event_type: string
  title: string
  body: string
  ok: boolean
  detail: string
  created_at: number
}

export interface QuotaBucket {
  id: string
  label: string
  remaining_pct: number | null
  reset_at: string | null
  detail: string
}

export interface QuotaCard {
  id: string
  provider: 'google' | 'gpt' | string
  title: string
  subtitle: string
  status: 'ok' | 'unlinked' | 'cooldown' | 'error' | string
  error: string
  buckets: QuotaBucket[]
}

export interface QuotaSnapshot {
  updated_at: number | null
  refresh_interval_sec: number
  refreshing: boolean
  cards: QuotaCard[]
}

export interface HermesStatus {
  installed: boolean
  version: string
  google_plugin_enabled: boolean
  authenticated: boolean
  email: string
  grant_remaining: string
  default_provider: string
  default_model: string
  available_models?: string[]
  master_provider: string
  master_model: string
  auth_pending: boolean
  auth_url: string
}
