import { useEffect, useState } from 'react'
import { Search, X, Hash, MessageSquare } from 'lucide-react'
import { api } from '../api'
import { agentDisplayName, formatAgentTitle } from '../agentIdentity'
import type { SearchResult } from '../types'

interface Props {
  open: boolean
  onClose: () => void
  onSelectResult: (channelId: number, topicId: number) => void
}

export function SearchModal({ open, onClose, onSelectResult }: Props) {
  const [query, setQuery] = useState('')
  const [results, setResults] = useState<SearchResult[]>([])
  const [loading, setLoading] = useState(false)

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, onClose])

  useEffect(() => {
    if (!open) return
    const q = query.trim()
    if (!q) {
      setResults([])
      return
    }
    const timer = setTimeout(async () => {
      setLoading(true)
      try {
        const res = await api.search(q)
        setResults(res.results || [])
      } catch {
        setResults([])
      } finally {
        setLoading(false)
      }
    }, 180)
    return () => clearTimeout(timer)
  }, [query, open])

  if (!open) return null

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center bg-black/70 backdrop-blur-sm p-4 pt-16 sm:pt-24"
      onClick={onClose}
    >
      <div
        className="w-full max-w-xl rounded-2xl border border-slate-800 bg-[#12161f] shadow-2xl overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center gap-3 border-b border-slate-800 px-4 py-3.5">
          <Search className="w-4 h-4 text-slate-400 shrink-0" />
          <input
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="全文搜索话题与消息（SQLite FTS5）…"
            className="flex-1 bg-transparent text-sm text-slate-100 placeholder-slate-500 outline-none"
            autoFocus
          />
          <button
            type="button"
            onClick={onClose}
            className="p-1 rounded-lg text-slate-400 hover:text-slate-200 hover:bg-slate-800 cursor-pointer"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="max-h-96 overflow-y-auto p-2">
          {loading && <div className="p-6 text-center text-xs text-slate-400">检索中…</div>}
          {!loading && query.trim() && results.length === 0 && (
            <div className="p-8 text-center text-xs text-slate-500">没有找到匹配的话题或消息</div>
          )}
          {!loading && !query.trim() && (
            <div className="p-8 text-center text-xs text-slate-500">
              输入关键词搜索所有频道的历史讨论、决策与代码记录
            </div>
          )}
          {results.map((r) => (
            <button
              key={`${r.topic_id}-${r.message_id}`}
              type="button"
              onClick={() => {
                onSelectResult(r.channel_id, r.topic_id)
                onClose()
              }}
              className="w-full text-left rounded-xl p-3 hover:bg-slate-800/70 transition cursor-pointer"
            >
              <div className="flex items-center gap-2 text-xs text-slate-400 mb-1">
                <span className="inline-flex items-center gap-1 text-indigo-300 font-medium">
                  <Hash className="w-3 h-3" />
                  {formatAgentTitle(r.channel_name)}
                </span>
                <span>·</span>
                <span className="truncate text-slate-200 font-medium">{formatAgentTitle(r.topic_title)}</span>
                <span className="ml-auto shrink-0 text-[11px] text-slate-500" title={r.sender_name}>
                  {agentDisplayName(r.sender_name)}
                </span>
              </div>
              <div className="flex items-start gap-2 text-xs text-slate-400 line-clamp-2">
                <MessageSquare className="w-3.5 h-3.5 shrink-0 mt-0.5 text-slate-500" />
                <span>{r.snippet}</span>
              </div>
            </button>
          ))}
        </div>
      </div>
    </div>
  )
}
