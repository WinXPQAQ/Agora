import { useState } from 'react'
import { agentDisplayName } from '../agentIdentity'
import type { Agent } from '../types'

type Authority = Pick<Agent, 'can_submit_decision' | 'reports_to'>

interface Props {
  value: Authority
  supervisors: Agent[]
  onChange: (change: Partial<Authority>) => void | Promise<void>
  disabled?: boolean
}

export function DecisionAuthorityFields({ value, supervisors, onChange, disabled }: Props) {
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  async function change(fields: Partial<Authority>) {
    setError('')
    setSaving(true)
    try {
      await onChange(fields)
    } catch (err) {
      setError(err instanceof Error ? err.message : '更新权限失败')
    } finally {
      setSaving(false)
    }
  }

  return (
    <fieldset disabled={saving || disabled} aria-busy={saving} className="min-w-0 space-y-2 text-xs">
      <label className="flex cursor-pointer items-center justify-between gap-2 text-slate-200">
        直接向 Master 提交拍板
        <input type="checkbox" role="switch" checked={value.can_submit_decision ?? false}
          onChange={(e) => void change({ can_submit_decision: e.target.checked })}
          className="relative h-4 w-7 shrink-0 cursor-pointer appearance-none rounded-full bg-slate-700 transition-colors
          before:absolute before:top-0.5 before:left-0.5 before:size-3 before:rounded-full before:bg-white before:transition-transform
          checked:bg-indigo-500 checked:before:translate-x-3 focus-visible:ring-2 focus-visible:ring-indigo-300 disabled:opacity-60" />
      </label>
      <label className="flex items-center justify-between gap-2 text-slate-400">
        <span className="shrink-0">直属上级</span>
        <select aria-label="直属上级" value={value.reports_to ?? ''}
          onChange={(e) => void change({ reports_to: e.target.value })}
          className="min-w-0 max-w-full truncate rounded-lg border border-slate-700 bg-[#0b0e14] px-2 py-1 text-xs text-slate-200 focus:border-indigo-400">
          <option value="">无</option>
          {supervisors.map((agent) => {
            const display = agentDisplayName(agent.name, agent.id)
            return (
              <option key={agent.id} value={agent.id}>
                {display !== agent.name ? `${display} (${agent.name})` : agent.name}
              </option>
            )
          })}
        </select>
      </label>
      {error && <p role="alert" className="text-rose-300">{error}</p>}
    </fieldset>
  )
}
