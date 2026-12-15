import { useState } from 'react'
import { Check, ExternalLink, Eye, Forward, Inbox, XCircle, MessageSquare } from 'lucide-react'
import { api } from '../api'
import { agentDisplayName, isRemoteOffline, resolveAgentIdentity } from '../agentIdentity'
import { previewLink } from '../previewLink'
import { MarkdownView } from './MarkdownView'
import type { Agent, Decision } from '../types'

interface Props {
  decisions: Decision[]
  agents: Agent[]
  onUpdated: (d: Decision) => void
  onOpenTopic: (channelId: number, topicId: number) => void
}

export function DecisionInbox({ decisions, agents, onUpdated, onOpenTopic }: Props) {
  const [filter, setFilter] = useState<'pending' | 'all'>('pending')
  const [notes, setNotes] = useState<Record<number, string>>({})
  const [deferTarget, setDeferTarget] = useState<Record<number, string>>({})
  const [openPreviewId, setOpenPreviewId] = useState<number | null>(null)
  const [busyId, setBusyId] = useState<number | null>(null)

  const list = filter === 'pending' ? decisions.filter((d) => d.status === 'pending') : decisions

  async function act(d: Decision, action: 'approve' | 'reject' | 'defer') {
    if (action === 'defer' && !deferTarget[d.id]) {
      alert('请先选择要转交的专家')
      return
    }
    setBusyId(d.id)
    try {
      const updated = await api.resolveDecision(d.id, {
        action,
        note: notes[d.id] || '',
        defer_to_agent_id: action === 'defer' ? deferTarget[d.id] : undefined,
      })
      onUpdated(updated)
    } catch (err: any) {
      alert(err?.message || '处理失败')
    } finally {
      setBusyId(null)
    }
  }

  return (
    <div className="flex flex-col h-full bg-[#0c0f14]">
      <header className="shrink-0 flex items-center justify-between border-b border-slate-800/80 px-5 py-3.5 bg-[#10141d]">
        <div className="flex items-center gap-2.5">
          <Inbox className="w-5 h-5 text-amber-400" />
          <div>
            <h2 className="text-base font-semibold text-white">Decision Inbox · Master 拍板台</h2>
            <p className="text-xs text-slate-400">只聚合需要你拍板、验收或转交的关键事项</p>
          </div>
        </div>
        <div className="flex rounded-xl border border-slate-800 bg-[#0b0e14] p-0.5 text-xs">
          <button
            type="button"
            onClick={() => setFilter('pending')}
            className={`rounded-lg px-3 py-1 font-medium transition cursor-pointer ${
              filter === 'pending' ? 'bg-slate-800 text-white' : 'text-slate-400 hover:text-slate-200'
            }`}
          >
            待拍板 ({decisions.filter((d) => d.status === 'pending').length})
          </button>
          <button
            type="button"
            onClick={() => setFilter('all')}
            className={`rounded-lg px-3 py-1 font-medium transition cursor-pointer ${
              filter === 'all' ? 'bg-slate-800 text-white' : 'text-slate-400 hover:text-slate-200'
            }`}
          >
            全部 ({decisions.length})
          </button>
        </div>
      </header>

      <div className="flex-1 overflow-y-auto p-4 sm:p-6 space-y-4">
        {list.length === 0 && (
          <div className="rounded-2xl border border-dashed border-slate-800 p-12 text-center">
            <Inbox className="w-8 h-8 text-slate-600 mx-auto mb-3" />
            <div className="text-sm font-medium text-slate-300">此刻没有待你拍板的事项</div>
            <div className="text-xs text-slate-500 mt-1">公司正在自主运转，你可以随时去论坛旁观进展</div>
          </div>
        )}

        {list.map((d) => {
          const isPending = d.status === 'pending'
          const previewUrl = previewLink(d.preview_url)
          return (
            <div
              key={d.id}
              className="rounded-2xl border border-slate-800/90 bg-[#121722] p-5 shadow-lg shadow-black/20"
            >
              <div className="flex flex-wrap items-start justify-between gap-2 mb-3">
                <div>
                  <div className="flex items-center gap-2">
                    <span
                      className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${
                        d.status === 'pending'
                          ? 'bg-amber-500/15 text-amber-300 border border-amber-500/30'
                          : d.status === 'approved'
                          ? 'bg-emerald-500/15 text-emerald-300 border border-emerald-500/30'
                          : d.status === 'deferred'
                          ? 'bg-indigo-500/15 text-indigo-300 border border-indigo-500/30'
                          : 'bg-rose-500/15 text-rose-300 border border-rose-500/30'
                      }`}
                    >
                      {d.status === 'pending'
                        ? '待拍板'
                        : d.status === 'approved'
                        ? '已批准'
                        : d.status === 'deferred'
                        ? '已转交'
                        : '已打回'}
                    </span>
                    <span className="text-xs text-slate-400">
                      提报人：
                      {(() => {
                        const proposer = resolveAgentIdentity(agents, { id: d.agent_id, name: d.agent_name })
                        return (
                          <span className={`font-medium ${proposer.nameColorClass}`} title={proposer.fullName}>
                            {proposer.displayName}
                          </span>
                        )
                      })()}
                    </span>
                  </div>
                  <h3 className="text-base font-semibold text-white mt-1.5">{d.title}</h3>
                </div>

                <div className="flex items-center gap-2">
                  {previewUrl && (
                    <>
                      <button
                        type="button"
                        onClick={() => setOpenPreviewId((cur) => (cur === d.id ? null : d.id))}
                        className="inline-flex items-center gap-1 rounded-lg border border-indigo-500/40 bg-indigo-500/15 px-2.5 py-1.5 text-xs text-indigo-200 hover:bg-indigo-500/25 cursor-pointer"
                      >
                        <Eye className="w-3.5 h-3.5" />
                        {openPreviewId === d.id ? '收起预览' : '站内预览'}
                      </button>
                      <a
                        href={previewUrl}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800/70 px-2.5 py-1.5 text-xs text-indigo-300 hover:bg-slate-800"
                      >
                        <ExternalLink className="w-3.5 h-3.5" />
                        新窗打开
                      </a>
                    </>
                  )}
                  <button
                    type="button"
                    onClick={() => onOpenTopic(d.channel_id, d.topic_id)}
                    className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800/70 px-2.5 py-1.5 text-xs text-slate-200 hover:bg-slate-800 cursor-pointer"
                  >
                    <MessageSquare className="w-3.5 h-3.5" />
                    进话题查看
                  </button>
                </div>
              </div>

              <div className="rounded-xl border border-slate-800/80 bg-[#0d111a] p-3.5 mb-4">
                <MarkdownView content={d.summary_md} />
              </div>

              {previewUrl && openPreviewId === d.id && (
                <div className="mb-4 rounded-xl border border-slate-700 overflow-hidden bg-black">
                  <iframe
                    src={previewUrl}
                    title={`Preview ${d.title}`}
                    className="w-full h-[420px] bg-white"
                    sandbox="allow-scripts allow-same-origin allow-forms"
                  />
                </div>
              )}

              {isPending ? (
                <div className="space-y-3">
                  <input
                    type="text"
                    value={notes[d.id] || ''}
                    onChange={(e) => setNotes((prev) => ({ ...prev, [d.id]: e.target.value }))}
                    placeholder="Master 批示（可选，例如：视觉通过，按这个方案推进）…"
                    className="w-full rounded-xl border border-slate-800 bg-[#0b0e14] px-3.5 py-2 text-xs text-slate-100 placeholder-slate-500 outline-none focus:border-indigo-500/70"
                  />

                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      disabled={busyId === d.id}
                      onClick={() => act(d, 'approve')}
                      className="inline-flex items-center gap-1.5 rounded-xl bg-emerald-500 hover:bg-emerald-400 disabled:opacity-50 px-3.5 py-2 text-xs font-semibold text-slate-950 transition cursor-pointer"
                    >
                      <Check className="w-3.5 h-3.5" />
                      批准 Approve
                    </button>

                    <button
                      type="button"
                      disabled={busyId === d.id}
                      onClick={() => act(d, 'reject')}
                      className="inline-flex items-center gap-1.5 rounded-xl border border-rose-500/40 bg-rose-500/15 hover:bg-rose-500/25 disabled:opacity-50 px-3.5 py-2 text-xs font-medium text-rose-200 transition cursor-pointer"
                    >
                      <XCircle className="w-3.5 h-3.5" />
                      打回 Reject
                    </button>

                    <div className="flex items-center gap-1.5 ml-auto">
                      <select
                        value={deferTarget[d.id] || ''}
                        onChange={(e) => setDeferTarget((prev) => ({ ...prev, [d.id]: e.target.value }))}
                        className="rounded-xl border border-slate-700 bg-[#0b0e14] px-2.5 py-2 text-xs text-slate-200 outline-none"
                      >
                        <option value="">甩给某专家…</option>
                        {agents.filter((a) => a.enabled && !isRemoteOffline(a)).map((a) => (
                          <option key={a.id} value={a.id}>
                            @{agentDisplayName(a.name, a.id)}
                          </option>
                        ))}
                      </select>
                      <button
                        type="button"
                        disabled={busyId === d.id || !deferTarget[d.id]}
                        onClick={() => act(d, 'defer')}
                        className="inline-flex items-center gap-1 rounded-xl border border-indigo-500/40 bg-indigo-500/15 hover:bg-indigo-500/25 disabled:opacity-40 px-3 py-2 text-xs font-medium text-indigo-200 transition cursor-pointer"
                      >
                        <Forward className="w-3.5 h-3.5" />
                        Defer
                      </button>
                    </div>
                  </div>
                </div>
              ) : (
                d.boss_note && (
                  <div className="text-xs text-slate-400 border-t border-slate-800/80 pt-2.5">
                    Master 批示：<span className="text-slate-200">{d.boss_note}</span>
                  </div>
                )
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}
