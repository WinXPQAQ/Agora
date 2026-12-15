import { agentIdentity, isRemoteOffline } from './agentIdentity'
import type { Agent } from './types'

export interface ActiveMention {
  start: number
  end: number
  query: string
}

export interface MentionReplacement {
  text: string
  cursor: number
}

// Disallow triggering `@` immediately after ASCII word/email local-part characters or another `@`.
const BLOCKED_PRECEDING_CHAR = /[A-Za-z0-9._%+＠@-]/
// Characters permitted inside an active mention query (Unicode letters/digits, _, -, .).
const QUERY_CHAR = /^[\p{L}\p{N}_.-]$/u
const MAX_MENTION_QUERY_LEN = 48

export function findActiveMention(text: string, cursorPos?: number | null): ActiveMention | null {
  if (!text) return null
  const end =
    cursorPos == null ? text.length : Math.max(0, Math.min(Math.trunc(cursorPos), text.length))
  if (end === 0) return null

  const minIndex = Math.max(0, end - MAX_MENTION_QUERY_LEN - 1)
  for (let i = end - 1; i >= minIndex; i--) {
    const ch = text[i]
    if (ch === '@' || ch === '＠') {
      const prev = i > 0 ? text[i - 1] : ''
      if (prev && BLOCKED_PRECEDING_CHAR.test(prev)) {
        return null
      }
      return {
        start: i,
        end,
        query: text.slice(i + 1, end),
      }
    }
    if (!QUERY_CHAR.test(ch)) {
      return null
    }
  }
  return null
}

export function applyMentionSelection(
  text: string,
  mention: ActiveMention | null,
  token: string,
  cursorPos?: number | null
): MentionReplacement {
  if (mention) {
    const before = text.slice(0, mention.start)
    const after = text.slice(mention.end)
    const trailingSpace = after.startsWith(' ') ? '' : ' '
    const inserted = `@${token}${trailingSpace}`
    const nextText = `${before}${inserted}${after}`
    const nextCursor = before.length + 1 + token.length + 1
    return { text: nextText, cursor: Math.min(nextCursor, nextText.length) }
  }

  const pos =
    cursorPos == null ? text.length : Math.max(0, Math.min(Math.trunc(cursorPos), text.length))
  const before = text.slice(0, pos)
  const after = text.slice(pos)
  const leadingSpace = before.length > 0 && !/\s$/.test(before) ? ' ' : ''
  const trailingSpace = after.startsWith(' ') ? '' : ' '
  const inserted = `${leadingSpace}@${token}${trailingSpace}`
  const nextText = `${before}${inserted}${after}`
  const nextCursor = before.length + leadingSpace.length + 1 + token.length + 1
  return { text: nextText, cursor: Math.min(nextCursor, nextText.length) }
}

export function filterMentionAgents(agents: readonly Agent[], query: string): Agent[] {
  const enabled = agents.filter((a) => a.enabled && !isRemoteOffline(a))
  const q = query.trim().toLowerCase()
  if (!q) return enabled

  const scored: { agent: Agent; rank: number; order: number }[] = []
  enabled.forEach((agent, order) => {
    const identity = agentIdentity(agent)
    const display = identity.displayName.toLowerCase()
    const full = agent.name.toLowerCase()
    const id = agent.id.toLowerCase()
    const subtitle = identity.subtitle.toLowerCase()
    const role = (agent.role_title || '').toLowerCase()

    let rank = -1
    if (display === q || id === q) rank = 0
    else if (display.startsWith(q)) rank = 1
    else if (id.startsWith(q) || full.startsWith(q)) rank = 2
    else if (display.includes(q)) rank = 3
    else if (subtitle.includes(q) || full.includes(q) || id.includes(q) || role.includes(q)) rank = 4

    if (rank >= 0) {
      scored.push({ agent, rank, order })
    }
  })

  scored.sort((a, b) => a.rank - b.rank || a.order - b.order)
  return scored.map((entry) => entry.agent)
}
