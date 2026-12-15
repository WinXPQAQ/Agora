import { agentIdentity } from '../agentIdentity'
import type { Agent } from '../types'

interface Props {
  agent?: Agent | null
  fallbackName?: string
  nameClassName?: string
}

export function AgentIdentity({ agent, fallbackName = '', nameClassName = 'text-sm font-semibold' }: Props) {
  const profile = agent ?? { name: fallbackName }
  const { displayName, subtitle, nameColorClass, colorClass } = agentIdentity(profile)

  return (
    <span className={`flex min-w-0 flex-1 flex-col gap-0.5 text-left ${nameClassName}`}>
      <span className={`block truncate leading-tight ${nameColorClass}`} title={profile.name}>{displayName}</span>
      {subtitle && (
        <span className={`block truncate text-[10px] font-medium leading-tight ${colorClass}`}>{subtitle}</span>
      )}
    </span>
  )
}
