import type { Channel, Topic } from './types'

// Busy turns, outstanding decisions and distillation coverage are checked
// together by HQ when Master confirms, including changes since opening the dialog.
export function rolloverProject(channel: Channel | null, topic: Topic): string | null {
  if (channel?.kind !== 'public' || channel.archived || channel.id !== topic.channel_id) return null
  if (topic.status !== 'open' || topic.continued_to_topic_id != null) return null
  return channel.project_key || null
}

export function rolloverTitle(value: string): string | null {
  const title = value.trim()
  return title && !title.includes('\0') && [...title].length <= 300 ? title : null
}
