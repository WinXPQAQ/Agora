import { useState } from 'react'
import { agentDisplayName, isRemoteOffline } from '../agentIdentity'
import { transport } from '../transport'
import type { Agent } from '../types'
import { useAvatarPreview } from './AvatarPreview'

const presenceDots = {
  offline: { label: '离线', color: 'bg-slate-500' },
  working: { label: '正在工作', color: 'bg-emerald-400' },
  waiting: { label: '等待回复', color: 'bg-yellow-400' },
  error: { label: '运行异常', color: 'bg-red-500' },
}

export function ChatAgentAvatar({ agent, fallbackName, className, preview = false }: { agent?: Agent; fallbackName: string; className: string; preview?: boolean }) {
  const presence = isRemoteOffline(agent)
    ? 'offline'
    : agent?.presence ?? (agent?.status === 'working' || agent?.status === 'error' ? agent.status : 'idle')
  const dot = presence === 'idle' || (agent?.id === 'master' && presence !== 'error') ? null : presenceDots[presence]
  const Avatar = preview ? PreviewableAgentAvatar : AgentAvatar
  return (
    <span className="inline-flex shrink-0 items-center gap-1.5">
      {dot ? (
        <span role="img" title={dot.label} aria-label={dot.label} className={`size-1.5 shrink-0 rounded-full ${dot.color}`} />
      ) : <span aria-hidden="true" className="size-1.5 shrink-0" />}
      <Avatar agent={agent} fallbackName={fallbackName} className={className} />
    </span>
  )
}

interface Props {
  agent?: Pick<Agent, 'name' | 'avatar_color' | 'avatar_url'> | null
  fallbackName?: string
  fallbackColor?: string
  className: string
  letters?: number
}

export function PreviewableAgentAvatar({ agent, ...props }: Omit<Props, 'agent'> & { agent?: Agent | null }) {
  const { openAvatarPreview } = useAvatarPreview()
  const avatar = <AgentAvatar agent={agent} {...props} />
  if (!agent?.avatar_url) return avatar
  return (
    <button type="button" aria-label={`预览 ${agent.name} 的头像`} aria-haspopup="dialog"
      onClick={(event) => openAvatarPreview(agent, event.currentTarget)}
      className="inline-flex shrink-0 cursor-pointer rounded-xl transition hover:brightness-110 focus-visible:outline-2 focus-visible:outline-indigo-300 motion-safe:active:scale-95">
      {avatar}
    </button>
  )
}

export function AgentAvatar({ agent, fallbackName = '', fallbackColor = '#6366f1', className, letters = 2 }: Props) {
  const url = agent?.avatar_url ? transport.resolveMediaUrl(agent.avatar_url) : ''
  const [failedUrl, setFailedUrl] = useState('')
  return (
    <span aria-hidden="true" className={`inline-flex shrink-0 items-center justify-center overflow-hidden font-bold text-white ${className}`}
      style={{ backgroundColor: agent?.avatar_color || fallbackColor }}>
      {url && url !== failedUrl ? (
        <img src={url} alt="" className="h-full w-full object-cover" onError={() => setFailedUrl(url)} />
      ) : (agent ? agentDisplayName(agent.name) : agentDisplayName(fallbackName)).slice(0, letters).toUpperCase()}
    </span>
  )
}
