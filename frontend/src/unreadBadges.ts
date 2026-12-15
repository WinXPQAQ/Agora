import type { Channel, Message, Topic } from './types'

export const QUIET_UNREAD_TOOLTIP = '免打扰未读（不计入总提醒）'
export const QUIET_UNREAD_BADGE_CLASS =
  'bg-slate-700/70 text-slate-300 border border-slate-600/60'
export const NORMAL_UNREAD_BADGE_CLASS = 'bg-indigo-500 text-white'

export function isQuietChannel(channel: Pick<Channel, 'kind'> | null | undefined): boolean {
  return channel?.kind === 'quiet_sync' || channel?.kind === 'agent_dm'
}

export function countTopicsTabUnread(
  channels: readonly Pick<Channel, 'kind' | 'unread_count'>[]
): number {
  return channels.reduce((sum, ch) => {
    if (ch.kind !== 'public') return sum
    return sum + Math.max(0, ch.unread_count || 0)
  }, 0)
}

export function countChatsTabUnread(
  channels: readonly Pick<Channel, 'kind' | 'unread_count'>[]
): number {
  return channels.reduce((sum, ch) => {
    if (ch.kind !== 'group' && ch.kind !== 'dm') return sum
    return sum + Math.max(0, ch.unread_count || 0)
  }, 0)
}

// The original anchor may be on an older page. Never substitute a later unread
// or move the divider when a previously streaming message above it finishes.
export function unreadDividerId(entry: Topic | null, messages: readonly Message[]): number | null {
  if (!entry || (entry.unread_count ?? 0) <= 0 || entry.last_read_at == null) return null
  const { id, last_read_at, first_unread_id } = entry
  let hasRead = false
  for (const m of messages) {
    if (m.topic_id !== id || m.status === 'streaming') continue
    if ((m.completed_at ?? m.created_at) <= last_read_at) {
      hasRead = true
    } else if (m.sender_type !== 'boss' && m.id === first_unread_id) {
      return hasRead ? m.id : null
    }
  }
  return null
}

export function unreadBadgeProps(channel: Pick<Channel, 'kind'> | null | undefined) {
  const quiet = isQuietChannel(channel)
  return {
    quiet,
    className: quiet ? QUIET_UNREAD_BADGE_CLASS : NORMAL_UNREAD_BADGE_CLASS,
    title: quiet ? QUIET_UNREAD_TOOLTIP : undefined,
  }
}
