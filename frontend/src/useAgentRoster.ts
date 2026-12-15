import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from './api'
import { RequestWindow } from './requestWindow'
import type { Agent } from './types'

type RosterChange = (agents: Agent[]) => Agent[]
type AgentStatus = Pick<Agent, 'status' | 'presence' | 'current_task' | 'active_topic_id' | 'started_at'>

export function useAgentRoster() {
  const [agents, setAgents] = useState<Agent[]>([])
  const roster = useRef(agents)
  const [firstSyncSettled, setFirstSyncSettled] = useState(false)
  const requests = useRef(new RequestWindow<'agents', void>())
  const timer = useRef<number | null>(null)
  const pendingChanges = useRef<RosterChange[] | null>(null)

  const store = useCallback((next: Agent[]) => {
    roster.current = next
    setAgents(next)
  }, [])

  const syncAgents = useCallback(() => {
    if (timer.current !== null) return
    timer.current = window.setTimeout(() => {
      timer.current = null
      requests.current.invalidate('agents')
      void requests.current.run('agents', async () => {
        const changes: RosterChange[] = []
        pendingChanges.current = changes
        try {
          const snapshot = await api.listAgents()
          store(changes.reduce((rows, apply) => apply(rows), snapshot))
        } finally {
          pendingChanges.current = null
          setFirstSyncSettled(true)
        }
      }).catch(() => {})
    }, 100)
  }, [store])

  useEffect(() => () => {
    if (timer.current !== null) window.clearTimeout(timer.current)
    timer.current = null
  }, [])

  const applyChange = useCallback((change: RosterChange) => {
    // Replay live changes over any older HTTP snapshot still in flight.
    pendingChanges.current?.push(change)
    store(change(roster.current))
  }, [store])

  const updateAgent = useCallback((agent: Agent) => {
    applyChange((rows) => rows.some((a) => a.id === agent.id)
      ? rows.map((a) => a.id === agent.id ? agent : a)
      : [...rows, agent])
  }, [applyChange])

  const updateAgentStatus = useCallback((id: string, status: AgentStatus | Pick<Agent, 'presence'>) => {
    if (!roster.current.some((a) => a.id === id)) syncAgents()
    applyChange((rows) => rows.map((a) => a.id === id ? { ...a, ...status } : a))
  }, [applyChange, syncAgents])

  return { agents, firstSyncSettled, syncAgents, updateAgent, updateAgentStatus }
}
