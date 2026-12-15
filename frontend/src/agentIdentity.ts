import type { Agent } from './types'

const modelFamilies = [
  {
    matches: /^gemini|^(?:neon|hydrogen|carbon|hermes)(?:[-_.:]|$)/i,
    shortName: /(?:^|[-_.:])(neon|hydrogen|carbon|flash-lite)(?:[-_.:]|$)/i,
    // The sidebar applies bg-slate-800 to the selected conversation button.
    nameColorClass: 'text-purple-200 in-[button.bg-slate-800]:text-purple-100',
    colorClass: 'text-purple-400',
  },
  {
    matches: /^gpt|^(?:sol|astra|codex)(?:[-_.:]|$)/i,
    shortName: /(?:^|[-_.:])(sol|astra|codex)(?:[-_.:]|$)/i,
    nameColorClass: 'text-slate-100',
    colorClass: 'text-slate-300',
  },
  {
    matches: /^claude|^(?:opus|sonnet)(?:[-_.:]|$)/i,
    shortName: /(?:^|[-_.:])(opus|sonnet|haiku)(?:[-_.:]|$)/i,
    nameColorClass: 'text-orange-200 in-[button.bg-slate-800]:text-orange-100',
    colorClass: 'text-orange-400',
  },
]

const TRIPLE_NAME_RE = /^([^\s_]+)_([^\s_]+)_([^\s_]+)$/u

export function isRemoteOffline(agent?: Pick<Agent, 'provider' | 'remote_online'>): boolean {
  return agent?.provider === 'remote_worker' && agent.remote_online === false
}

function isCoreAgent(name: string, id?: string | null): boolean {
  return id === 'master' || id === 'gpt-agora' || name === 'Agora' || name === 'GPT_Agora'
}

export function agentDisplayName(name: string, id?: string | null): string {
  if (!name) return ''
  if (isCoreAgent(name, id)) return name
  const parts = TRIPLE_NAME_RE.exec(name)
  return parts?.[3] ?? name
}

export function agentMentionToken(agent: Pick<Agent, 'name'> & Partial<Pick<Agent, 'id'>>): string {
  return agentDisplayName(agent.name, agent.id)
}

type IdentityFields = Pick<Agent, 'name'> & Partial<Pick<Agent, 'id' | 'model' | 'provider'>>

export function agentProject(agent: IdentityFields): string | null {
  if (isCoreAgent(agent.name, agent.id)) return 'Agora'
  if (agent.name === 'Agora_ioa' && (!agent.id || agent.id === 'agora-ioa')) return 'Agora'
  const parts = TRIPLE_NAME_RE.exec(agent.name)
  return parts?.[2] ?? null
}

function formatShortModel(model: string, shortName: string | undefined): string {
  if (!shortName) return model
  const lower = shortName.toLowerCase()
  if (lower === 'astra' || lower === 'sol') {
    const ver = new RegExp(`(?:^|[-_.:])(\\d+(?:\\.\\d+)?)(?=[-_.:]${lower}(?:[-_.:]|$))|(?:^|[-_.:])${lower}[-_.:](\\d+(?:[.-]\\d+)?)(?:[-_.:]|$)`, 'i').exec(model)
    const raw = ver?.[1] ?? ver?.[2]
    return raw ? `${lower} ${raw.replace('-', '.')}` : lower
  }
  if (lower === 'opus') {
    const ver = /(?:^|[-_.:])opus[-_.:](\d+(?:[.-]\d+)?)(?:[-_.:]|$)/i.exec(model)
    const raw = ver?.[1]
    return raw ? `opus ${raw.replace('-', '.')}` : 'opus'
  }
  return lower
}

export function agentIdentity(agent: IdentityFields) {
  const core = isCoreAgent(agent.name, agent.id)
  const parts = core ? null : TRIPLE_NAME_RE.exec(agent.name)
  const project = agentProject(agent)
  const provider = agent.provider?.trim() ?? ''
  const model = agent.model?.trim().split('/').at(-1) || parts?.[1] || (provider === 'remote_worker' ? '远程节点' : provider)
  const family = modelFamilies.find((entry) => entry.matches.test(model))
    ?? modelFamilies.find((entry) => entry.matches.test(provider))
  const shortModel = formatShortModel(model, family?.shortName.exec(model)?.[1])

  return {
    displayName: parts?.[3] ?? agent.name,
    subtitle: [project, shortModel].filter(Boolean).join(' · '),
    nameColorClass: family?.nameColorClass ?? 'text-slate-100',
    colorClass: family?.colorClass ?? 'text-slate-400',
  }
}

export function resolveAgentIdentity(
  agents: readonly IdentityFields[],
  ref: { id?: string | null; name?: string | null }
) {
  const rawName = ref.name ?? ''
  const matched =
    (ref.id ? agents.find((a) => a.id === ref.id) : undefined) ??
    (rawName
      ? agents.find(
          (a) =>
            a.name === rawName ||
            agentDisplayName(a.name, a.id) === agentDisplayName(rawName, ref.id)
        )
      : undefined)
  const identity = agentIdentity(matched ?? { id: ref.id ?? undefined, name: rawName })
  return {
    ...identity,
    fullName: matched?.name || rawName,
    agent: matched ?? null,
  }
}

export function formatAgentTitle(
  title: string,
  agents?: readonly (Pick<Agent, 'name'> & Partial<Pick<Agent, 'id'>>)[]
): string {
  if (!title) return ''
  if (title.includes(' ↔ ')) {
    const formatted = title
      .split(' ↔ ')
      .map((part) => formatAgentTitle(part.trim(), agents))
      .join(' ↔ ')
    return formatted
  }
  if (TRIPLE_NAME_RE.test(title) && !isCoreAgent(title)) {
    return agentDisplayName(title)
  }
  if (agents && agents.length > 0) {
    let result = title
    for (const agent of agents) {
      const display = agentDisplayName(agent.name, agent.id)
      if (display !== agent.name && result.includes(agent.name)) {
        result = result.split(agent.name).join(display)
      }
    }
    return result
  }
  return title
}
