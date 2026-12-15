import { FormEvent, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { X } from 'lucide-react'
import { agentIdentity, agentMentionToken } from '../agentIdentity'
import {
  ActiveMention,
  applyMentionSelection,
  filterMentionAgents,
  findActiveMention,
} from '../mentionTrigger'
import type { Agent } from '../types'
import { AgentAvatar } from './AgentAvatar'

interface NewTopicModalProps {
  channelName?: string
  agents: Agent[]
  title: string
  content: string
  onChange: (patch: Partial<{ title: string; content: string }>) => void
  onSubmit: (e: FormEvent) => void
  onClose: () => void
}

export function NewTopicModal({
  channelName,
  agents,
  title,
  content,
  onChange,
  onSubmit,
  onClose,
}: NewTopicModalProps) {
  const [activeMention, setActiveMention] = useState<ActiveMention | null>(null)
  const [mentionIndex, setMentionIndex] = useState(0)

  const composerRef = useRef<HTMLDivElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const mentionListRef = useRef<HTMLDivElement>(null)
  const pendingCursorRef = useRef<number | null>(null)
  const isComposingRef = useRef(false)

  const mentionCandidates = useMemo(
    () => filterMentionAgents(agents, activeMention?.query ?? ''),
    [agents, activeMention?.query]
  )
  const showMentionMenu = activeMention !== null && mentionCandidates.length > 0
  const safeMentionIndex = mentionCandidates.length
    ? Math.min(mentionIndex, mentionCandidates.length - 1)
    : 0

  useEffect(() => {
    setMentionIndex(0)
  }, [activeMention?.start, activeMention?.query])

  useEffect(() => {
    if (!showMentionMenu) return
    const list = mentionListRef.current
    const activeEl = list?.children[safeMentionIndex] as HTMLElement | undefined
    activeEl?.scrollIntoView({ block: 'nearest' })
  }, [showMentionMenu, safeMentionIndex])

  useEffect(() => {
    if (!showMentionMenu) return
    const onPointerDown = (event: PointerEvent) => {
      if (composerRef.current && !composerRef.current.contains(event.target as Node)) {
        setActiveMention(null)
      }
    }
    document.addEventListener('pointerdown', onPointerDown)
    return () => document.removeEventListener('pointerdown', onPointerDown)
  }, [showMentionMenu])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      if (event.isComposing || isComposingRef.current) return
      event.preventDefault()
      if (showMentionMenu) {
        setActiveMention(null)
      } else {
        onClose()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [showMentionMenu, onClose])

  useEffect(() => {
    const win = window as any
    win.__agoraNewTopicBack = () => {
      if (showMentionMenu) {
        setActiveMention(null)
        return true
      }
      return false
    }
    return () => {
      delete win.__agoraNewTopicBack
    }
  }, [showMentionMenu])

  useLayoutEffect(() => {
    const cursor = pendingCursorRef.current
    if (cursor === null) return
    pendingCursorRef.current = null
    const target = textareaRef.current
    if (!target) return
    target.focus()
    target.setSelectionRange(cursor, cursor)
  }, [content])

  function syncMention(val: string, cursorPos?: number | null) {
    setActiveMention(findActiveMention(val, cursorPos))
  }

  function insertMention(agent: Agent) {
    const el = textareaRef.current
    const cursorPos = el?.selectionStart ?? content.length
    const currentMention = activeMention ?? findActiveMention(content, cursorPos)
    const { text: next, cursor } = applyMentionSelection(
      content,
      currentMention,
      agentMentionToken(agent),
      cursorPos
    )
    pendingCursorRef.current = cursor
    onChange({ content: next })
    setActiveMention(null)
    setMentionIndex(0)
  }

  return (
    <div
      className="fixed inset-0 z-50 bg-black/75 backdrop-blur-sm flex items-center justify-center p-4"
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="开启新话题"
        className="w-full max-w-lg rounded-2xl border border-slate-800 bg-[#12161f] p-5 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between mb-4">
          <h3 className="text-sm font-semibold text-white">
            在 #{channelName} 开启新话题
          </h3>
          <button
            type="button"
            onClick={onClose}
            className="p-1 text-slate-400 hover:text-white cursor-pointer"
          >
            <X className="w-4 h-4" />
          </button>
        </div>
        <form onSubmit={onSubmit} className="space-y-3">
          <div>
            <label className="block text-xs text-slate-400 mb-1">话题标题 *</label>
            <input
              required
              value={title}
              onChange={(e) => onChange({ title: e.target.value })}
              placeholder="清晰的一句话主题，例如：重构登录鉴权流程"
              className="w-full rounded-xl border border-slate-800 bg-[#0b0e14] px-3 py-2 text-xs text-slate-100 outline-none focus:border-indigo-500"
              autoFocus
            />
          </div>
          <div ref={composerRef} className="relative">
            <label className="block text-xs text-slate-400 mb-1">
              首帖内容（可写 @Agora / @Vesper / @Cinderrook 等召唤专家）*
            </label>

            {showMentionMenu && (
              <div
                role="listbox"
                aria-label="选择要提及的专家"
                className="absolute bottom-full left-0 right-0 sm:right-auto mb-2 sm:w-72 rounded-xl border border-slate-700/90 bg-[#121826]/95 backdrop-blur-md p-1.5 shadow-2xl shadow-black/60 z-50"
              >
                <div className="flex items-center justify-between px-2 py-1 text-[10px] font-medium tracking-wider text-slate-400">
                  <span>召唤专家 (@mention)</span>
                  <span className="hidden sm:inline text-[9px] text-slate-500">↑↓ · Enter · Esc</span>
                </div>
                <div ref={mentionListRef} className="max-h-48 sm:max-h-56 overflow-y-auto overscroll-contain space-y-0.5">
                  {mentionCandidates.map((a, idx) => {
                    const identity = agentIdentity(a)
                    const selected = idx === safeMentionIndex
                    return (
                      <button
                        key={a.id}
                        type="button"
                        role="option"
                        aria-selected={selected}
                        onMouseDown={(e) => e.preventDefault()}
                        onMouseEnter={() => setMentionIndex(idx)}
                        onClick={() => insertMention(a)}
                        title={`${a.name} (${a.role_title})`}
                        className={`w-full flex items-center gap-2 rounded-lg px-2 py-1.5 text-left text-xs transition cursor-pointer ${
                          selected
                            ? 'bg-indigo-500/20 ring-1 ring-indigo-400/40'
                            : 'hover:bg-slate-800/80'
                        }`}
                      >
                        <AgentAvatar agent={a} letters={1} className="w-5 h-5 rounded text-[10px]" />
                        <span className={`font-medium truncate ${identity.nameColorClass}`}>{identity.displayName}</span>
                        <span className="ml-auto shrink-0 text-[10px] text-slate-400">{identity.subtitle || `@${a.id}`}</span>
                      </button>
                    )
                  })}
                </div>
              </div>
            )}

            <textarea
              ref={textareaRef}
              required
              rows={4}
              enterKeyHint="enter"
              value={content}
              onChange={(e) => {
                const el = e.target
                onChange({ content: el.value })
                syncMention(el.value, el.selectionStart)
              }}
              onClick={(e) => syncMention(e.currentTarget.value, e.currentTarget.selectionStart)}
              onKeyUp={(e) => {
                if (['ArrowUp', 'ArrowDown', 'Enter', 'Tab', 'Escape'].includes(e.key)) return
                syncMention(e.currentTarget.value, e.currentTarget.selectionStart)
              }}
              onCompositionStart={() => {
                isComposingRef.current = true
              }}
              onCompositionEnd={(e) => {
                isComposingRef.current = false
                syncMention(e.currentTarget.value, e.currentTarget.selectionStart)
              }}
              onKeyDown={(e) => {
                if (showMentionMenu && !e.nativeEvent.isComposing && !isComposingRef.current) {
                  if (e.key === 'ArrowDown') {
                    e.preventDefault()
                    setMentionIndex((idx) => (idx + 1) % mentionCandidates.length)
                    return
                  }
                  if (e.key === 'ArrowUp') {
                    e.preventDefault()
                    setMentionIndex((idx) => (idx - 1 + mentionCandidates.length) % mentionCandidates.length)
                    return
                  }
                  if ((e.key === 'Enter' && !e.metaKey && !e.ctrlKey) || e.key === 'Tab') {
                    e.preventDefault()
                    const chosen = mentionCandidates[safeMentionIndex]
                    if (chosen) insertMention(chosen)
                    return
                  }
                  if (e.key === 'Escape') {
                    e.preventDefault()
                    e.stopPropagation()
                    e.nativeEvent.stopPropagation()
                    setActiveMention(null)
                    return
                  }
                }
              }}
              placeholder="@Agora 帮我看一下当前容器和 4090 的显存使用情况…"
              className="w-full rounded-xl border border-slate-800 bg-[#0b0e14] px-3 py-2 text-xs text-slate-100 outline-none focus:border-indigo-500"
            />
          </div>
          <div className="flex justify-end gap-2 pt-2">
            <button
              type="button"
              onClick={onClose}
              className="rounded-xl border border-slate-800 px-3.5 py-2 text-xs text-slate-300 cursor-pointer"
            >
              取消
            </button>
            <button
              type="submit"
              className="rounded-xl bg-indigo-500 hover:bg-indigo-400 px-4 py-2 text-xs font-semibold text-white cursor-pointer"
            >
              发布话题
            </button>
          </div>
        </form>
      </div>
    </div>
  )
}
