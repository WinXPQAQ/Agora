import { agentProject } from './agentIdentity'
import type { Agent, Channel, Decision } from './types'

export const DM_PROJECT_COLLAPSED_STORAGE_KEY = 'agora_dm_project_collapsed_v1'
export const FALLBACK_DM_GROUP = '其他'

export type DmGroupStatus = 'error' | 'working' | 'pending_decision' | 'waiting' | null

export interface DmChannelItem {
  channel: Channel
  agent: Agent | undefined
  project: string | null
}

export interface DmProjectGroup {
  project: string
  items: DmChannelItem[]
  unreadCount: number
  status: DmGroupStatus
  hasPendingDecision: boolean
}

export interface GroupedDmChannels {
  pinned: DmChannelItem[]
  groups: DmProjectGroup[]
}

export const DM_GROUP_STATUS_META: Record<
  Exclude<DmGroupStatus, null>,
  { label: string; dotClass: string }
> = {
  error: { label: '组内有成员运行异常', dotClass: 'bg-red-500' },
  working: { label: '组内有成员正在工作', dotClass: 'bg-emerald-400 animate-pulse' },
  pending_decision: { label: '组内有待拍板事项', dotClass: 'bg-amber-400' },
  waiting: { label: '组内有成员等待回复', dotClass: 'bg-yellow-400' },
}

export function isAgoraCoreProject(project: string | null | undefined): boolean {
  return !!project && project.toLowerCase() === 'agora'
}

function summarizeGroupStatus(
  items: readonly DmChannelItem[],
  pendingDecisionAgentIds: ReadonlySet<string>
): { status: DmGroupStatus; hasPendingDecision: boolean } {
  let hasError = false
  let hasWorking = false
  let hasPendingDecision = false
  let hasWaiting = false

  for (const { agent } of items) {
    if (!agent) continue
    const presence =
      agent.presence ?? (agent.status === 'working' || agent.status === 'error' ? agent.status : 'idle')
    if (presence === 'error' || agent.status === 'error') hasError = true
    else if (presence === 'working' || agent.status === 'working') hasWorking = true
    else if (presence === 'waiting') hasWaiting = true
    if (pendingDecisionAgentIds.has(agent.id)) hasPendingDecision = true
  }

  // Priority: error (red) > working (green) > pending decision (amber) > waiting (yellow)
  const status: DmGroupStatus = hasError
    ? 'error'
    : hasWorking
    ? 'working'
    : hasPendingDecision
    ? 'pending_decision'
    : hasWaiting
    ? 'waiting'
    : null

  return { status, hasPendingDecision }
}

export function groupDmChannelsByProject(
  dmChannels: readonly Channel[],
  agents: readonly Agent[],
  decisions: readonly Pick<Decision, 'agent_id' | 'status'>[] = []
): GroupedDmChannels {
  const agentById = new Map(agents.map((a) => [a.id, a]))
  const pendingDecisionAgentIds = new Set(
    decisions.filter((d) => d.status === 'pending').map((d) => d.agent_id)
  )

  const pinned: DmChannelItem[] = []
  const groupOrder: string[] = []
  const groupBuckets = new Map<string, DmChannelItem[]>()

  for (const channel of dmChannels) {
    const agent = channel.dm_agent_id ? agentById.get(channel.dm_agent_id) : undefined
    const project = agentProject(agent ?? { id: channel.dm_agent_id ?? undefined, name: channel.name })
    const item: DmChannelItem = { channel, agent, project }

    if (isAgoraCoreProject(project)) {
      pinned.push(item)
      continue
    }

    const bucketKey = project || FALLBACK_DM_GROUP
    let bucket = groupBuckets.get(bucketKey)
    if (!bucket) {
      bucket = []
      groupBuckets.set(bucketKey, bucket)
      groupOrder.push(bucketKey)
    }
    bucket.push(item)
  }

  const groups: DmProjectGroup[] = groupOrder.map((project) => {
    const items = groupBuckets.get(project)!
    const unreadCount = items.reduce((sum, { channel }) => sum + (channel.unread_count || 0), 0)
    const { status, hasPendingDecision } = summarizeGroupStatus(items, pendingDecisionAgentIds)
    return { project, items, unreadCount, status, hasPendingDecision }
  })

  return { pinned, groups }
}

export function loadCollapsedDmProjects(storage?: Pick<Storage, 'getItem'> | null): Record<string, boolean> {
  try {
    const raw = (storage ?? window.localStorage).getItem(DM_PROJECT_COLLAPSED_STORAGE_KEY)
    if (!raw) return {}
    const parsed = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {}
    const result: Record<string, boolean> = {}
    for (const [key, value] of Object.entries(parsed)) {
      if (typeof key === 'string' && typeof value === 'boolean' && !isAgoraCoreProject(key)) {
        result[key] = value
      }
    }
    return result
  } catch {
    return {}
  }
}

export function saveCollapsedDmProjects(
  state: Record<string, boolean>,
  storage?: Pick<Storage, 'setItem'> | null
): void {
  try {
    const clean: Record<string, boolean> = {}
    for (const [key, value] of Object.entries(state)) {
      if (value && !isAgoraCoreProject(key)) clean[key] = true
    }
    ;(storage ?? window.localStorage).setItem(DM_PROJECT_COLLAPSED_STORAGE_KEY, JSON.stringify(clean))
  } catch {
    // ignore storage errors
  }
}
