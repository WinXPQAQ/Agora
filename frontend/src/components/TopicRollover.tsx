import { useLayoutEffect, useRef, useState } from 'react'
import { ArrowLeft, ArrowRight, Loader2, Milestone } from 'lucide-react'
import { rolloverTitle } from '../topicRollover'
import type { Topic } from '../types'

export function TopicContinuation({ topic, onSelect }: { topic: Topic; onSelect: (id: number) => void }) {
  const { continued_from_topic_id: from, continued_to_topic_id: to } = topic
  if (!from && !to) return null
  return (
    <div className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 border-b border-slate-800 bg-slate-900/60 px-3.5 py-1.5 text-xs text-slate-300 md:px-5">
      {from && (
        <button type="button" onClick={() => onSelect(from)}
          className="inline-flex max-w-full cursor-pointer items-center gap-1 py-1.5 text-slate-400 hover:text-indigo-200">
          <ArrowLeft className="size-3.5 shrink-0" />
          承接自 #{from}
        </button>
      )}
      {to && (
        <>
          <span className="leading-relaxed">本话题已阶段沉淀并接力至新话题</span>
          <button type="button" onClick={() => onSelect(to)}
            className="ml-auto inline-flex max-w-full cursor-pointer items-center gap-1 rounded-lg bg-indigo-400/10 px-2 py-1.5 font-medium text-indigo-200 hover:bg-indigo-400/20">
            前往 #{to}
            <ArrowRight className="size-3.5 shrink-0" />
          </button>
        </>
      )}
    </div>
  )
}

export interface RolloverTarget {
  project: string
  topic: Topic
  busy?: boolean
  error?: string
}

export function RolloverDialog({ target, onCancel, onConfirm }: {
  target: RolloverTarget
  onCancel: () => void
  onConfirm: (title: string) => void
}) {
  const ref = useRef<HTMLDialogElement>(null)
  const [draft, setDraft] = useState('')
  const title = rolloverTitle(draft)
  const { topic, busy, error } = target
  useLayoutEffect(() => {
    const dialog = ref.current!
    dialog.showModal()
    return () => dialog.close()
  }, [])

  return (
    <dialog ref={ref} aria-label="接力新话题"
      className="fixed inset-0 m-auto max-h-[90dvh] w-[calc(100%-2rem)] max-w-sm overflow-y-auto rounded-2xl border border-slate-700 bg-[#12161f] text-slate-100 shadow-2xl backdrop:bg-black/70 backdrop:backdrop-blur-sm"
      onCancel={event => { event.preventDefault(); if (!busy) onCancel() }}
      onClick={event => { if (!busy && event.target === event.currentTarget) onCancel() }}
      onKeyDown={event => event.stopPropagation()}>
      <form className="space-y-4 p-5" onSubmit={event => {
        event.preventDefault()
        if (!busy && title) onConfirm(title)
      }}>
        <div>
          <h3 className="flex items-center gap-2 text-sm font-semibold">
            <Milestone className="size-4 text-indigo-300" />接力新话题
          </h3>
          <p className="mt-2 truncate text-xs text-slate-300" title={topic.title}>#{topic.id} · {topic.title}</p>
          <p className="mt-1 text-xs leading-relaxed text-slate-400">
            确认后将本话题标为已完成，并在同一频道开启新阶段。历史消息可随时回看。
          </p>
        </div>
        <label className="block text-xs text-slate-300">
          新阶段标题
          <input required autoFocus value={draft} disabled={busy} onChange={e => setDraft(e.target.value)}
            className="mt-1.5 w-full rounded-xl border border-slate-700 bg-[#0b0e14] px-3 py-2.5 text-sm text-slate-100 outline-none focus:border-indigo-400" />
        </label>
        {draft.trim() && !title ? (
          <p role="alert" className="text-xs text-amber-300">
            {draft.includes('\0') ? '标题不能包含空字符' : '标题最多 300 个字符'}
          </p>
        ) : error && (
          <p role="alert" className="text-xs leading-relaxed text-amber-300 [overflow-wrap:anywhere]">{error}</p>
        )}
        <div className="flex justify-end gap-2 text-xs">
          <button type="button" onClick={onCancel} disabled={busy}
            className="cursor-pointer rounded-xl border border-slate-700 px-3.5 py-2.5 text-slate-300 hover:bg-slate-800 disabled:opacity-50">
            取消
          </button>
          <button type="submit" disabled={busy || !title}
            className="inline-flex cursor-pointer items-center gap-1.5 rounded-xl bg-indigo-500 px-4 py-2.5 font-semibold text-white hover:bg-indigo-400 disabled:cursor-not-allowed disabled:opacity-50">
            {busy && <Loader2 className="size-3.5 animate-spin" />}
            确认接力
          </button>
        </div>
      </form>
    </dialog>
  )
}
