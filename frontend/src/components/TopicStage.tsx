import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ClipboardEvent, type FormEvent } from 'react'
import {
  ArrowLeft,
  AtSign,
  BrainCircuit,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Copy,
  CornerDownRight,
  Eye,
  Forward,
  Hash,
  History,
  Loader2,
  Milestone,
  Paperclip,
  Reply,
  Send,
  SmilePlus,
  Square,
  Terminal,
  Users,
  X,
  Zap,
} from 'lucide-react'
import { api } from '../api'
import {
  agentDisplayName,
  agentIdentity,
  agentMentionToken,
  formatAgentTitle,
  isRemoteOffline,
  resolveAgentIdentity,
} from '../agentIdentity'
import {
  applyMentionSelection,
  filterMentionAgents,
  findActiveMention,
  type ActiveMention,
} from '../mentionTrigger'
import { transport } from '../transport'
import { rolloverProject } from '../topicRollover'
import { MessageStream } from './MessageStream'
import { TopicContinuation } from './TopicRollover'
import { MarkdownView } from './MarkdownView'
import { AgentAvatar, ChatAgentAvatar, PreviewableAgentAvatar } from './AgentAvatar'
import type { Agent, Attachment, Channel, Message, Topic } from '../types'

interface Props {
  topic: Topic
  channel: Channel | null
  messages: Message[]
  unreadDividerId: number | null
  agents: Agent[]
  globalPaused: boolean
  hasMoreMessages?: boolean
  loadingOlder?: boolean
  totalMessages?: number
  onLoadOlder?: () => Promise<void> | void
  historyTopics?: Topic[]
  onSelectTopic: (topicId: number) => void
  onRollover?: (project: string) => void
  onBackMobile?: () => void
  onTopicUpdated: (topic: Topic) => void
  onMessageAdded: (msg: Message) => void
  onMessageUpdated?: (msg: Message) => void
}

const QUICK_EMOJIS = ['👍', '👌', '✅', '🔥', '🎉', '👀', '❤️']

function fmtTime(ts: number): string {
  const d = new Date(ts * 1000)
  return d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
}

export function TopicStage({
  topic,
  channel,
  messages,
  unreadDividerId,
  agents,
  globalPaused,
  hasMoreMessages = false,
  loadingOlder = false,
  totalMessages,
  onLoadOlder,
  historyTopics = [],
  onSelectTopic,
  onRollover,
  onBackMobile,
  onTopicUpdated,
  onMessageAdded,
  onMessageUpdated,
}: Props) {
  const isObserver = channel?.kind === 'agent_dm'
  const isDirectChat = channel?.kind === 'group' || channel?.kind === 'dm' || isObserver
  const isGroupChat = channel?.kind === 'group'
  const isMasterDm = channel?.kind === 'dm'
  const project = rolloverProject(channel, topic)

  const draftStorageKey = `agora_draft_topic_${topic.id}`
  const [draft, setDraft] = useState(() => {
    try {
      return localStorage.getItem(`agora_draft_topic_${topic.id}`) || ''
    } catch {
      return ''
    }
  })
  const [attachments, setAttachments] = useState<Attachment[]>([])
  const [replyTo, setReplyTo] = useState<Message | null>(null)
  const [uploading, setUploading] = useState(false)
  const [sending, setSending] = useState(false)
  const [steerMode, setSteerMode] = useState(false)
  const [activeMention, setActiveMention] = useState<ActiveMention | null>(null)
  const [mentionIndex, setMentionIndex] = useState(0)
  const [showDeferMenu, setShowDeferMenu] = useState(false)
  const [showHistoryMenu, setShowHistoryMenu] = useState(false)
  const [reactPickerMsgId, setReactPickerMsgId] = useState<number | null>(null)
  const [copiedMsgId, setCopiedMsgId] = useState<number | null>(null)
  const [highlightedMsgId, setHighlightedMsgId] = useState<number | null>(null)
  const [deferNote, setDeferNote] = useState('')
  const [expandedTraces, setExpandedTraces] = useState<Record<number, boolean>>({})
  const [lightboxUrl, setLightboxUrl] = useState<string | null>(null)
  const [showSummaryDrawer, setShowSummaryDrawer] = useState(false)
  const [nowSec, setNowSec] = useState(() => Date.now() / 1000)

  const fileInputRef = useRef<HTMLInputElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const composerRef = useRef<HTMLDivElement>(null)
  const mentionListRef = useRef<HTMLDivElement>(null)
  const pendingCursorRef = useRef<number | null>(null)
  const isComposingRef = useRef(false)
  const msgRefs = useRef<Record<number, HTMLDivElement | null>>({})

  const workingAgents = agents.filter(
    (a) => a.status === 'working' && a.active_topic_id === topic.id
  )
  const hasWorkingHere = workingAgents.length > 0
  const dmPartner = isMasterDm ? agents.find((a) => a.id === channel?.dm_agent_id) : null
  const dmName = isMasterDm ? dmPartner?.name || channel.name : undefined
  const dmIdentity = dmName ? agentIdentity(dmPartner ?? { name: dmName }) : null
  const observerPeers = isObserver
    ? [channel?.peer_agent_a, channel?.peer_agent_b]
        .map((id) => agents.find((a) => a.id === id))
        .filter(Boolean) as Agent[]
    : []

  useEffect(() => {
    if (!hasWorkingHere) {
      setSteerMode(false)
      return
    }
    const id = setInterval(() => setNowSec(Date.now() / 1000), 1000)
    return () => clearInterval(id)
  }, [hasWorkingHere])

  useEffect(() => {
    try {
      const saved = localStorage.getItem(draftStorageKey) || ''
      setDraft(saved)
      requestAnimationFrame(() => {
        if (textareaRef.current) {
          textareaRef.current.style.height = 'auto'
          textareaRef.current.style.height = `${Math.min(textareaRef.current.scrollHeight, 144)}px`
        }
      })
    } catch {
      setDraft('')
    }
    setReplyTo(null)
    setActiveMention(null)
    setMentionIndex(0)
    setShowDeferMenu(false)
    setShowHistoryMenu(false)
    setReactPickerMsgId(null)
    setShowSummaryDrawer(false)
  }, [draftStorageKey])

  // Expose stage-level back handler for Android native back button
  useEffect(() => {
    const win = window as any
    win.__agoraStageBack = () => {
      if (lightboxUrl) {
        setLightboxUrl(null)
        return true
      }
      if (activeMention !== null) {
        setActiveMention(null)
        return true
      }
      if (showSummaryDrawer) {
        setShowSummaryDrawer(false)
        return true
      }
      if (showDeferMenu) {
        setShowDeferMenu(false)
        return true
      }
      if (showHistoryMenu) {
        setShowHistoryMenu(false)
        return true
      }
      if (reactPickerMsgId != null) {
        setReactPickerMsgId(null)
        return true
      }
      return false
    }
    return () => {
      delete win.__agoraStageBack
    }
  }, [lightboxUrl, activeMention, showSummaryDrawer, showDeferMenu, showHistoryMenu, reactPickerMsgId])

  function saveDraft(val: string) {
    setDraft(val)
    try {
      if (val) localStorage.setItem(draftStorageKey, val)
      else localStorage.removeItem(draftStorageKey)
      window.dispatchEvent(
        new CustomEvent('agora-draft-changed', { detail: { topicId: topic.id, hasDraft: !!val.trim() } })
      )
    } catch {
      // ignore
    }
  }

  async function handleFileSelect(files: FileList | File[]) {
    const arr = Array.from(files)
    if (!arr.length) return
    setUploading(true)
    try {
      const uploaded: Attachment[] = []
      for (const f of arr) {
        uploaded.push(await api.uploadFile(f))
      }
      setAttachments((prev) => [...prev, ...uploaded])
    } catch (err: any) {
      alert(`上传失败: ${err?.message || err}`)
    } finally {
      setUploading(false)
    }
  }

  function handlePaste(e: ClipboardEvent<HTMLTextAreaElement>) {
    const files: File[] = []
    for (const item of Array.from(e.clipboardData.items)) {
      if (item.kind === 'file') {
        const f = item.getAsFile()
        if (f) files.push(f)
      }
    }
    if (files.length > 0) {
      e.preventDefault()
      handleFileSelect(files)
    }
  }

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

  function syncMention(val: string, cursorPos?: number | null) {
    setActiveMention(findActiveMention(val, cursorPos))
  }

  function handleDraftChange(val: string, cursorPos?: number | null) {
    saveDraft(val)
    syncMention(val, cursorPos)
  }

  useLayoutEffect(() => {
    const cursor = pendingCursorRef.current
    if (cursor === null) return
    pendingCursorRef.current = null
    const target = textareaRef.current
    if (!target) return
    target.focus()
    target.setSelectionRange(cursor, cursor)
    target.style.height = 'auto'
    target.style.height = `${Math.min(target.scrollHeight, 144)}px`
  }, [draft])

  function insertMention(agent: Agent) {
    const el = textareaRef.current
    const cursorPos = el?.selectionStart ?? draft.length
    const currentMention = activeMention ?? findActiveMention(draft, cursorPos)
    const { text: next, cursor } = applyMentionSelection(
      draft,
      currentMention,
      agentMentionToken(agent),
      cursorPos
    )
    pendingCursorRef.current = cursor
    saveDraft(next)
    setActiveMention(null)
    setMentionIndex(0)
  }

  async function handleSend(e?: FormEvent) {
    if (e) e.preventDefault()
    if (isObserver) return
    const content = draft.trim()
    if (!content && attachments.length === 0) return
    setSending(true)
    try {
      const msg = await api.postMessage(topic.id, {
        content: content || '(附件)',
        attachments,
        steer: hasWorkingHere && steerMode,
        reply_to_message_id: replyTo?.id ?? null,
      })
      onMessageAdded(msg)
      saveDraft('')
      if (textareaRef.current) textareaRef.current.style.height = 'auto'
      setAttachments([])
      setReplyTo(null)
      setActiveMention(null)
      setMentionIndex(0)
    } catch (err: any) {
      alert(`发送失败: ${err?.message || err}`)
    } finally {
      setSending(false)
    }
  }

  async function handleToggleResolve() {
    const nextStatus = topic.status === 'resolved' ? 'open' : 'resolved'
    try {
      const updated = await api.patchTopic(topic.id, { status: nextStatus })
      onTopicUpdated(updated)
    } catch (err: any) {
      alert(err?.message || '操作失败')
    }
  }

  async function handleDefer(agent: Agent) {
    try {
      const res = await api.deferTopic(topic.id, agent.id, deferNote.trim())
      if (res.message) onMessageAdded(res.message)
      setDeferNote('')
      setShowDeferMenu(false)
    } catch (err: any) {
      alert(err?.message || '转交失败')
    }
  }

  async function handleInterrupt(agentId: string) {
    try {
      await api.interruptAgent(agentId)
    } catch (err: any) {
      alert(err?.message || '停止失败')
    }
  }

  async function handleReact(messageId: number, emoji: string) {
    if (isObserver) return
    setReactPickerMsgId(null)
    try {
      const updated = await api.toggleReaction(messageId, emoji)
      onMessageUpdated?.(updated)
    } catch (err: any) {
      alert(err?.message || '表态失败')
    }
  }

  function scrollToMessage(msgId: number) {
    const el = msgRefs.current[msgId]
    if (!el) return
    el.scrollIntoView({ behavior: 'smooth', block: 'center' })
    setHighlightedMsgId(msgId)
    setTimeout(() => setHighlightedMsgId((cur) => (cur === msgId ? null : cur)), 1600)
  }

  function copyMessage(m: Message) {
    navigator.clipboard?.writeText(m.content_md || '')
    setCopiedMsgId(m.id)
    setTimeout(() => setCopiedMsgId((cur) => (cur === m.id ? null : cur)), 1500)
  }

  const headerTitle = isMasterDm
    ? dmIdentity?.displayName || agentDisplayName(channel?.name || topic.title)
    : isGroupChat
    ? channel?.name || topic.title
    : isObserver
    ? observerPeers.length >= 2
      ? observerPeers.map((p) => agentIdentity(p).displayName).join(' ↔ ')
      : formatAgentTitle(channel?.name || topic.title, agents)
    : formatAgentTitle(topic.title, agents)
  const headerTitleTooltip = isMasterDm
    ? dmName
    : isObserver
    ? observerPeers.length >= 2
      ? observerPeers.map((p) => p.name).join(' ↔ ')
      : channel?.name
    : undefined

  return (
    <div className="flex flex-col h-full bg-[#0c0f14] min-w-0">
      {/* Header */}
      <header className="shrink-0 flex min-[600px]:max-md:flex-wrap items-center gap-2.5 border-b border-slate-800/80 px-3.5 md:px-5 py-3 bg-[#10141d]/95 backdrop-blur">
        {onBackMobile && (
          <button
            type="button"
            aria-label="返回列表"
            onClick={onBackMobile}
            className="md:hidden p-1.5 -ml-1 rounded-lg text-slate-400 hover:text-white hover:bg-slate-800 cursor-pointer"
          >
            <ArrowLeft className="w-4 h-4" />
          </button>
        )}

        {/* Channel / Partner Leading Avatar */}
        {isMasterDm && dmPartner && (
          <ChatAgentAvatar preview agent={dmPartner} fallbackName={dmPartner.name} className="w-8 h-8 rounded-xl text-xs" />
        )}
        {isGroupChat && (
          <div className="w-8 h-8 rounded-xl bg-indigo-500/20 border border-indigo-500/35 flex items-center justify-center text-indigo-300 shrink-0">
            <Users className="w-4 h-4" />
          </div>
        )}
        {isObserver && (
          <div className="w-8 h-8 rounded-xl bg-violet-500/20 border border-violet-500/35 flex items-center justify-center text-violet-300 shrink-0">
            <Eye className="w-4 h-4" />
          </div>
        )}

        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <h2 title={headerTitleTooltip} className="text-sm sm:text-base font-semibold text-white truncate">{headerTitle}</h2>
            {isObserver && (
              <span className="shrink-0 rounded-full bg-violet-500/15 border border-violet-500/35 px-2 py-0.5 text-[10px] font-medium text-violet-200">
                旁观只读
              </span>
            )}
            {!isDirectChat && topic.status === 'resolved' && (
              <span className="shrink-0 rounded-full bg-emerald-500/15 border border-emerald-500/30 px-2 py-0.5 text-[11px] font-medium text-emerald-300">
                已完成
              </span>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-slate-400 mt-0.5 min-w-0">
            {dmIdentity ? (
              <span className={`min-w-0 truncate text-[10px] leading-tight font-medium ${dmIdentity.colorClass}`}>{dmIdentity.subtitle}</span>
            ) : isGroupChat ? (
              <span className="truncate">群组 · 输入 @ 提及专家</span>
            ) : isObserver ? (
              <span className="truncate">员工间 1v1 实时对话（Master 透明旁观）</span>
            ) : (
              <>
                {channel && (
                  <span className="inline-flex min-w-0 max-w-full items-center gap-1">
                    <Hash className="w-3 h-3 text-slate-500 shrink-0" />
                    <span className="truncate">{channel.name}</span>
                  </span>
                )}
                <span className="shrink-0">·</span>
                <span className="shrink-0 whitespace-nowrap">{totalMessages ?? messages.length} 条消息</span>
                {project && onRollover && (
                  <button type="button" aria-label="接力新话题" title="接力新话题" aria-haspopup="dialog"
                    onClick={() => onRollover(project)}
                    className="inline-flex shrink-0 cursor-pointer items-center gap-1 rounded-full border border-slate-700 bg-slate-800/60 px-2 py-0.5 text-[11px] text-slate-300 hover:border-indigo-500/50 hover:text-indigo-200">
                    <Milestone className="size-3.5" />接力
                  </button>
                )}
              </>
            )}
            {topic.context_summary && (
              <button
                type="button"
                onClick={() => setShowSummaryDrawer((v) => !v)}
                className="inline-flex items-center gap-1 rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2 py-0.5 text-[10px] font-medium text-emerald-300 hover:bg-emerald-500/20 cursor-pointer shrink-0 whitespace-nowrap"
                title="已自动压缩早期上下文给专家阅读，完整对话历史仍永久保留"
              >
                <BrainCircuit className="w-3 h-3 shrink-0" />
                <span>上下文已管理</span>
              </button>
            )}
          </div>
        </div>

        {/* Group Quick-@ Member Avatars */}
        {isGroupChat && (
          <div className="hidden min-[600px]:flex min-[600px]:max-md:order-last min-[600px]:max-md:basis-full md:max-w-[42%] items-center gap-1.5 overflow-x-auto p-1">
            {agents.filter((a) => a.enabled).map((a) => {
              const identity = agentIdentity(a)
              return (
                <div key={a.id} className="relative inline-flex shrink-0 items-center rounded-lg bg-slate-800/60 ring-1 ring-slate-700">
                  {a.avatar_url && <PreviewableAgentAvatar agent={a} className="size-7 rounded-lg" />}
                  <button
                    type="button"
                    onClick={() => insertMention(a)}
                    className="grid size-7 place-items-center rounded-lg text-[10px] text-slate-300 hover:bg-slate-700 hover:text-white cursor-pointer"
                    title={`点击 @${identity.displayName} · ${a.name} (${a.role_title})`}
                  >
                    {a.avatar_url ? <AtSign className="size-3.5" /> : <AgentAvatar agent={a} className="size-7 rounded-lg" />}
                  </button>
                  {a.status === 'working' && (
                    <span className="pointer-events-none absolute -top-0.5 left-5 w-2 h-2 rounded-full bg-emerald-400 ring-2 ring-[#10141d] animate-pulse" />
                  )}
                </div>
              )
            })}
          </div>
        )}

        {/* History Topics Switcher (for Group / DM with multiple archived topics) */}
        {isDirectChat && historyTopics.length > 1 && (
          <div className="relative">
            <button
              type="button"
              onClick={() => setShowHistoryMenu((v) => !v)}
              className="inline-flex items-center gap-1 rounded-lg border border-slate-700/80 bg-slate-800/60 hover:bg-slate-800 px-2.5 py-1.5 text-xs font-medium text-slate-200 transition cursor-pointer"
              title="切换历史话题记录"
            >
              <History className="w-3.5 h-3.5 text-slate-400" />
              <span className="hidden md:inline">记录 ({historyTopics.length})</span>
            </button>
            {showHistoryMenu && (
              <div className="absolute right-0 mt-2 w-64 rounded-xl border border-slate-700 bg-[#141925] p-2 shadow-2xl z-30 max-h-72 overflow-y-auto space-y-1">
                <div className="px-2 py-1 text-[10px] font-semibold uppercase text-slate-400">
                  会话记录 / 历史话题
                </div>
                {historyTopics.map((ht) => (
                  <button
                    key={ht.id}
                    type="button"
                    onClick={() => {
                      onSelectTopic(ht.id)
                      setShowHistoryMenu(false)
                    }}
                    className={`w-full text-left rounded-lg px-2.5 py-2 text-xs transition cursor-pointer ${
                      ht.id === topic.id
                        ? 'bg-indigo-500/20 text-indigo-200 font-medium'
                        : 'text-slate-300 hover:bg-slate-800'
                    }`}
                  >
                    <div className="truncate">{formatAgentTitle(ht.title, agents)}</div>
                    <div className="text-[10px] text-slate-500 mt-0.5">{ht.message_count} 条消息</div>
                  </button>
                ))}
              </div>
            )}
          </div>
        )}

        {/* Defer (non-observer only) */}
        {!isObserver && (
          <div className="relative">
            <button
              type="button"
              onClick={() => setShowDeferMenu((v) => !v)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700/80 bg-slate-800/60 hover:bg-slate-800 px-2.5 py-1.5 text-xs font-medium text-slate-200 transition cursor-pointer"
              title="转交给指定专家处理 (Defer)"
            >
              <Forward className="w-3.5 h-3.5 text-indigo-400" />
              <span className={isDirectChat ? 'hidden md:inline' : 'hidden lg:inline'}>转交</span>
            </button>

            {showDeferMenu && (
              <div className="absolute right-0 mt-2 w-64 rounded-xl border border-slate-700/80 bg-[#141925] p-3 shadow-2xl z-30">
                <div className="text-xs font-medium text-slate-300 mb-2">转交给某位专家（Defer）</div>
                <input
                  type="text"
                  value={deferNote}
                  onChange={(e) => setDeferNote(e.target.value)}
                  placeholder="补充一句指示（可选）"
                  className="w-full rounded-lg border border-slate-700 bg-[#0b0e14] px-2.5 py-1.5 text-xs text-slate-100 outline-none focus:border-indigo-500 mb-2"
                />
                <div className="space-y-1 max-h-48 overflow-y-auto">
                  {agents.filter((a) => a.enabled && !isRemoteOffline(a)).map((agent) => {
                    const identity = agentIdentity(agent)
                    return (
                      <button
                        key={agent.id}
                        type="button"
                        onClick={() => handleDefer(agent)}
                        title={agent.name}
                        className="w-full flex items-center gap-2 rounded-lg px-2 py-1.5 text-left text-xs hover:bg-slate-800 transition cursor-pointer"
                      >
                        <AgentAvatar agent={agent} letters={1} className="w-5 h-5 rounded-md text-[10px]" />
                        <div className="min-w-0 flex-1">
                          <div className={`font-medium truncate ${identity.nameColorClass}`}>{identity.displayName}</div>
                          <div className="text-[11px] text-slate-400 truncate">{identity.subtitle || agent.role_title}</div>
                        </div>
                      </button>
                    )
                  })}
                </div>
              </div>
            )}
          </div>
        )}

        {/* Resolve toggle for Forum Topics */}
        {!isDirectChat && !topic.continued_to_topic_id && (
          <button
            type="button"
            aria-label={topic.status === 'resolved' ? '重开' : '完成'}
            onClick={handleToggleResolve}
            className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition cursor-pointer ${
              topic.status === 'resolved'
                ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-300 hover:bg-emerald-500/25'
                : 'border-slate-700/80 bg-slate-800/60 text-slate-200 hover:bg-slate-800'
            }`}
          >
            <CheckCircle2 className="w-3.5 h-3.5" />
            <span className="hidden lg:inline">{topic.status === 'resolved' ? '重开' : '完成'}</span>
          </button>
        )}
      </header>

      {!isDirectChat && <TopicContinuation topic={topic} onSelect={onSelectTopic} />}

      {/* Active Working Banner */}
      {hasWorkingHere && (
        <div className="shrink-0 flex flex-wrap items-center gap-2 border-b border-indigo-500/25 bg-indigo-950/35 px-4 py-2 text-xs">
          {workingAgents.map((a) => {
            const elapsed = a.started_at ? Math.max(0, Math.floor(nowSec - a.started_at)) : 0
            const identity = agentIdentity(a)
            return (
              <div key={a.id} className="flex items-center gap-2 flex-1 min-w-[200px]">
                <Loader2 className="w-3.5 h-3.5 text-indigo-400 animate-spin shrink-0" />
                <span className={`font-semibold ${identity.nameColorClass}`} title={a.name}>{identity.displayName}</span>
                <span className="text-slate-300 truncate">{a.current_task || '正在思考并执行任务…'}</span>
                <span className="text-slate-500 tabular-nums shrink-0">{elapsed}s</span>
                <button
                  type="button"
                  onClick={() => handleInterrupt(a.id)}
                  className="ml-auto inline-flex items-center gap-1 rounded-md border border-rose-500/40 bg-rose-500/15 hover:bg-rose-500/25 px-2 py-0.5 text-[11px] font-medium text-rose-200 transition cursor-pointer"
                >
                  <Square className="w-2.5 h-2.5 fill-current" />
                  急停
                </button>
              </div>
            )
          })}
        </div>
      )}

      {/* Rolling Context Summary Preview Drawer */}
      {showSummaryDrawer && topic.context_summary && (
        <div className="shrink-0 border-b border-emerald-500/25 bg-[#0e1718] px-4 py-3 text-xs">
          <div className="flex items-center justify-between gap-2 mb-1.5">
            <div className="flex items-center gap-1.5 font-semibold text-emerald-300">
              <BrainCircuit className="w-3.5 h-3.5" />
              <span>自动滚动上下文摘要（全量原文仍完整保存在数据库）</span>
            </div>
            <button
              type="button"
              onClick={() => setShowSummaryDrawer(false)}
              className="p-0.5 text-slate-400 hover:text-white cursor-pointer"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
          <pre className="whitespace-pre-wrap font-sans text-[11px] leading-relaxed text-slate-300 max-h-40 overflow-y-auto bg-black/25 rounded-lg p-2.5 border border-slate-800/80">
            {topic.context_summary}
          </pre>
        </div>
      )}

      <MessageStream
        messages={messages}
        unreadDividerId={unreadDividerId}
        hasMoreMessages={hasMoreMessages}
        loadingOlder={loadingOlder}
        totalMessages={totalMessages ?? topic.message_count}
        onLoadOlder={onLoadOlder}
        empty={
          <div className="py-16 text-center text-xs text-slate-500">
            {isObserver
              ? '两位专家尚未在此私聊室发起对话，开启对话后会实时出现在这里。'
              : '暂无消息，发出第一句话开始协作吧。'}
          </div>
        }
      >
        {(m) => {
          const isBoss = m.sender_type === 'boss'
          const isSystem = m.sender_type === 'system'
          const isStreaming = m.status === 'streaming'
          const traceOpen = expandedTraces[m.id] ?? isStreaming
          const hasTraces = m.traces && m.traces.length > 0
          const isHighlighted = highlightedMsgId === m.id

          if (isSystem) {
            return (
              <div className="flex items-center justify-center gap-2 py-1 text-xs text-slate-400">
                <span className="inline-flex max-w-full flex-wrap items-center gap-1.5 rounded-2xl border border-slate-800 bg-slate-900/80 px-3 py-1 [overflow-wrap:anywhere]">
                  <CornerDownRight className="w-3 h-3 shrink-0 text-indigo-400" />
                  <span>{m.content_md}</span>
                  <span className="shrink-0 text-slate-500">{fmtTime(m.created_at)}</span>
                </span>
              </div>
            )
          }

          const senderIdentity = isBoss ? null : resolveAgentIdentity(agents, { id: m.sender_id, name: m.sender_name })
          const senderDisplayName = isBoss ? m.sender_name : (senderIdentity?.displayName || m.sender_name)
          const senderFullName = isBoss ? m.sender_name : (senderIdentity?.fullName || m.sender_name)

          return (
            <div
              ref={(el) => {
                msgRefs.current[m.id] = el
              }}
              className={`group flex min-w-0 items-start gap-2.5 transition-colors rounded-2xl p-1 -m-1 ${
                isBoss ? 'flex-row-reverse' : 'flex-row'
              } ${isHighlighted ? 'bg-indigo-500/15 ring-1 ring-indigo-400/40' : ''}`}
            >
              {/* Avatar */}
              <PreviewableAgentAvatar agent={isBoss ? null : agents.find((a) => a.id === m.sender_id)}
                fallbackName={isBoss ? 'M' : senderDisplayName} fallbackColor={isBoss ? '#4f46e5' : m.sender_color}
                className="w-8 h-8 rounded-xl text-xs mt-0.5 shadow-sm" />

              <div
                className={`min-w-0 flex flex-col max-w-[86%] sm:max-w-[78%] ${
                  isBoss ? 'items-end' : 'items-start'
                }`}
              >
                {/* Sender Meta Row */}
                <div
                  className={`flex items-center gap-1.5 mb-1 px-0.5 ${
                    isBoss ? 'flex-row-reverse' : 'flex-row'
                  }`}
                >
                  <span
                    className={`text-xs font-semibold ${isBoss ? 'text-slate-200' : (senderIdentity?.nameColorClass || 'text-slate-200')}`}
                    title={senderFullName}
                  >
                    {senderDisplayName}
                  </span>
                  {isBoss && (
                    <span className="rounded bg-indigo-500/20 border border-indigo-400/30 px-1.5 py-0.5 text-[9px] font-semibold text-indigo-200">
                      Master
                    </span>
                  )}
                  {isStreaming && (
                    <span className="inline-flex items-center gap-1 rounded-full bg-indigo-500/15 border border-indigo-500/30 px-2 py-0.5 text-[10px] text-indigo-300">
                      <span className="w-1.5 h-1.5 rounded-full bg-indigo-400 animate-pulse" />
                      执行中
                    </span>
                  )}
                  {m.status === 'interrupted' && (
                    <span className="rounded-full bg-amber-500/15 border border-amber-500/30 px-2 py-0.5 text-[10px] text-amber-300">
                      已中断
                    </span>
                  )}
                  {m.status === 'error' && (
                    <span className="rounded-full bg-rose-500/15 border border-rose-500/30 px-2 py-0.5 text-[10px] text-rose-300">
                      异常
                    </span>
                  )}
                  <span className="text-[11px] text-slate-500">{fmtTime(m.created_at)}</span>
                  {m.duration_ms != null && m.duration_ms > 0 && (
                    <span className="text-[10px] text-slate-600 tabular-nums">
                      {(m.duration_ms / 1000).toFixed(1)}s
                    </span>
                  )}
                </div>

                {/* Collapsible AI Execution Traces (Agents) */}
                {hasTraces && (
                  <div className="mb-1.5 w-full rounded-xl border border-slate-800/90 bg-[#0f131c] overflow-hidden">
                    <button
                      type="button"
                      onClick={() =>
                        setExpandedTraces((prev) => ({ ...prev, [m.id]: !traceOpen }))
                      }
                      className="w-full flex items-center gap-2 px-3 py-1.5 text-[11px] text-slate-400 hover:text-slate-200 transition cursor-pointer"
                    >
                      {traceOpen ? (
                        <ChevronDown className="w-3.5 h-3.5 text-slate-500" />
                      ) : (
                        <ChevronRight className="w-3.5 h-3.5 text-slate-500" />
                      )}
                      <Terminal className="w-3 h-3 text-indigo-400 shrink-0" />
                      <span className="shrink-0">执行轨迹 · {m.traces.length} 步</span>
                      <span className="ml-auto truncate text-slate-500">
                        {m.traces[m.traces.length - 1]?.text}
                      </span>
                    </button>
                    {traceOpen && (
                      <div className="border-t border-slate-800/80 px-3 py-2 space-y-1 font-mono text-[11px] text-slate-400 bg-[#0a0d13]">
                        {m.traces.map((tr, idx) => (
                          <div key={idx} className="flex items-start gap-2">
                            <span className="text-slate-600 shrink-0">{fmtTime(tr.ts)}</span>
                            <span className="text-indigo-400/80 shrink-0">[{tr.kind}]</span>
                            <span className="text-slate-300 break-all">{tr.text}</span>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}

                {/* Main Message Bubble */}
                {(m.content_md || isStreaming) && (
                  <div
                    className={`max-w-full min-w-0 overflow-hidden rounded-2xl px-3.5 py-2.5 border shadow-sm ${
                      isBoss
                        ? 'bg-[#1c2541] border-indigo-400/30 rounded-tr-sm text-slate-100'
                        : 'bg-[#131926] border-slate-800/90 rounded-tl-sm text-slate-100'
                    }`}
                  >
                    {/* Quoted Reply Block */}
                    {m.reply_to && (
                      <button
                        type="button"
                        onClick={() => scrollToMessage(m.reply_to!.id)}
                        className="mb-2 w-full text-left rounded-lg border-l-2 border-indigo-400 bg-black/25 px-2.5 py-1.5 text-[11px] text-slate-300 hover:bg-black/35 transition cursor-pointer"
                      >
                        <div className="font-semibold text-indigo-300 truncate">
                          回复 {agentDisplayName(m.reply_to.sender_name)}
                        </div>
                        <div className="text-slate-400 line-clamp-2 mt-0.5">{m.reply_to.snippet}</div>
                      </button>
                    )}

                    {m.content_md ? (
                      <MarkdownView content={m.content_md} />
                    ) : (
                      <div className="text-xs text-slate-400 flex items-center gap-2">
                        <Loader2 className="w-3.5 h-3.5 animate-spin text-indigo-400" />
                        <span>正在思考与生成回复…</span>
                      </div>
                    )}
                  </div>
                )}

                {/* Attachments */}
                {m.attachments && m.attachments.length > 0 && (
                  <div className={`mt-2 flex flex-wrap gap-2 ${isBoss ? 'justify-end' : 'justify-start'}`}>
                    {m.attachments.map((att) => {
                      const isImg = att.mime?.startsWith('image/')
                      const resolvedUrl = transport.resolveMediaUrl(att.url)
                      if (isImg) {
                        return (
                          <button
                            key={att.id}
                            type="button"
                            onClick={() => setLightboxUrl(resolvedUrl)}
                            className="group relative rounded-xl overflow-hidden border border-slate-800 bg-slate-900 hover:border-indigo-500/50 transition cursor-pointer"
                          >
                            <img
                              src={resolvedUrl}
                              alt={att.name}
                              className="max-h-56 max-w-[240px] object-cover"
                            />
                            <div className="absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/80 to-transparent px-2.5 py-1 text-[11px] text-slate-200 truncate">
                              {att.name}
                            </div>
                          </button>
                        )
                      }
                      return (
                        <a
                          key={att.id}
                          href={resolvedUrl}
                          target="_blank"
                          rel="noreferrer"
                          className="inline-flex max-w-full items-center gap-2 rounded-xl border border-slate-800 bg-[#121722] px-3 py-2 text-xs text-slate-200 hover:border-indigo-500/50"
                        >
                          <Paperclip className="w-3.5 h-3.5 shrink-0 text-slate-400" />
                          <span className="truncate">{att.name}</span>
                        </a>
                      )
                    })}
                  </div>
                )}

                {/* Reactions + Quick Action Row */}
                <div
                  className={`mt-1.5 flex flex-wrap items-center gap-1.5 relative ${
                    isBoss ? 'justify-end' : 'justify-start'
                  }`}
                >
                  {(m.reactions || []).map((r) => (
                    <button
                      key={r.emoji}
                      type="button"
                      disabled={isObserver}
                      onClick={() => handleReact(m.id, r.emoji)}
                      title={r.actors.map((actor) => agentDisplayName(actor)).join(', ')}
                      className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] transition ${
                        isObserver ? 'cursor-default' : 'cursor-pointer'
                      } ${
                        r.by_boss
                          ? 'border-indigo-400/50 bg-indigo-500/20 text-indigo-100'
                          : 'border-slate-800 bg-[#121722] text-slate-300 hover:border-slate-700'
                      }`}
                    >
                      <span>{r.emoji}</span>
                      <span className="tabular-nums text-[10px]">{r.count}</span>
                    </button>
                  ))}

                  {/* Action Buttons (always gently accessible on touch, crisp on hover) */}
                  {!isStreaming && (
                    <div className="inline-flex items-center gap-0.5 opacity-75 sm:opacity-0 sm:group-hover:opacity-100 transition">
                      {!isObserver && (
                        <>
                          <button
                            type="button"
                            onClick={() => {
                              setReplyTo(m)
                              textareaRef.current?.focus()
                            }}
                            className="p-1 rounded-md text-slate-500 hover:text-slate-200 hover:bg-slate-800/80 cursor-pointer"
                            title="引用回复"
                          >
                            <Reply className="w-3.5 h-3.5" />
                          </button>
                          <button
                            type="button"
                            onClick={() => setReactPickerMsgId((cur) => (cur === m.id ? null : m.id))}
                            className="p-1 rounded-md text-slate-500 hover:text-slate-200 hover:bg-slate-800/80 cursor-pointer"
                            title="表情回应"
                          >
                            <SmilePlus className="w-3.5 h-3.5" />
                          </button>
                        </>
                      )}
                      <button
                        type="button"
                        onClick={() => copyMessage(m)}
                        className="p-1 rounded-md text-slate-500 hover:text-slate-200 hover:bg-slate-800/80 cursor-pointer"
                        title="复制内容"
                      >
                        {copiedMsgId === m.id ? (
                          <Check className="w-3.5 h-3.5 text-emerald-400" />
                        ) : (
                          <Copy className="w-3.5 h-3.5" />
                        )}
                      </button>
                    </div>
                  )}

                  {/* Quick Emoji Popover */}
                  {reactPickerMsgId === m.id && !isObserver && (
                    <div
                      className={`absolute bottom-full mb-1.5 z-30 flex items-center gap-1 rounded-full border border-slate-700 bg-[#151c2c] px-2 py-1 shadow-xl ${
                        isBoss ? 'right-0' : 'left-0'
                      }`}
                    >
                      {QUICK_EMOJIS.map((em) => (
                        <button
                          key={em}
                          type="button"
                          onClick={() => handleReact(m.id, em)}
                          className="w-7 h-7 rounded-full hover:bg-slate-800 flex items-center justify-center text-sm transition cursor-pointer"
                        >
                          {em}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            </div>
          )
        }}
      </MessageStream>

      {/* Bottom Area: Read-only Observer Banner OR Composer */}
      {isObserver ? (
        <div className="shrink-0 border-t border-slate-800/80 bg-[#10141d] px-4 py-3 safe-pb flex items-center justify-center gap-2 text-xs text-slate-400">
          <Eye className="w-4 h-4 text-violet-400 shrink-0" />
          <span>旁观模式 · 正在实时查看员工间 1v1 私聊（Master 仅可阅读，不可在此发言）</span>
        </div>
      ) : (
        <div
          ref={composerRef}
          className="shrink-0 border-t border-slate-800/80 bg-[#10141d] px-3.5 sm:px-5 py-3 safe-pb relative"
        >
          {globalPaused && (
            <div className="mb-2 rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-1.5 text-xs text-amber-200">
              全公司当前处于「紧急暂停」状态：你可以留言记录，恢复运行后专家才会接单。
            </div>
          )}

          {/* @mention popup */}
          {showMentionMenu && (
            <div
              role="listbox"
              aria-label="选择要提及的专家"
              className="absolute bottom-full left-3.5 right-3.5 sm:right-auto sm:left-5 mb-2 sm:w-72 rounded-xl border border-slate-700/90 bg-[#121826]/95 backdrop-blur-md p-1.5 shadow-2xl shadow-black/60 z-40"
            >
              <div className="flex items-center justify-between px-2 py-1 text-[10px] font-medium tracking-wider text-slate-400">
                <span>召唤专家 (@mention)</span>
                <span className="hidden sm:inline text-[9px] text-slate-500">↑↓ · Enter · Esc</span>
              </div>
              <div ref={mentionListRef} className="max-h-56 overflow-y-auto overscroll-contain space-y-0.5">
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

          {/* Quote Reply Preview Strip */}
          {replyTo && (
            <div className="mb-2 flex items-center gap-2 rounded-xl border border-indigo-500/30 bg-indigo-500/10 px-3 py-1.5 text-xs">
              <Reply className="w-3.5 h-3.5 text-indigo-400 shrink-0" />
              <div className="min-w-0 flex-1 truncate text-slate-300">
                <span className="font-semibold text-indigo-200">
                  回复 {replyTo.sender_type === 'boss' ? replyTo.sender_name : agentDisplayName(replyTo.sender_name, replyTo.sender_id)}：
                </span>
                <span>{replyTo.content_md.slice(0, 90)}</span>
              </div>
              <button
                type="button"
                onClick={() => setReplyTo(null)}
                className="text-slate-400 hover:text-white p-0.5 cursor-pointer"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          )}

          {/* Pending attachment chips */}
          {attachments.length > 0 && (
            <div className="flex flex-wrap gap-2 mb-2">
              {attachments.map((att) => (
                <div
                  key={att.id}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800/80 px-2.5 py-1 text-xs text-slate-200"
                >
                  <Paperclip className="w-3 h-3 text-indigo-400" />
                  <span className="max-w-[160px] truncate">{att.name}</span>
                  <button
                    type="button"
                    onClick={() => setAttachments((prev) => prev.filter((x) => x.id !== att.id))}
                    className="text-slate-400 hover:text-rose-300 cursor-pointer"
                  >
                    <X className="w-3 h-3" />
                  </button>
                </div>
              ))}
            </div>
          )}

          <form onSubmit={handleSend} className="flex items-end gap-2">
            <input
              ref={fileInputRef}
              type="file"
              multiple
              className="hidden"
              onChange={(e) => {
                if (e.target.files) handleFileSelect(e.target.files)
                e.target.value = ''
              }}
            />
            <button
              type="button"
              onClick={() => fileInputRef.current?.click()}
              disabled={uploading}
              className="p-2.5 rounded-xl border border-slate-800 bg-[#0b0e14] text-slate-400 hover:text-slate-200 hover:border-slate-700 transition cursor-pointer shrink-0"
              title="上传图片或文件（也支持直接粘贴截图）"
            >
              {uploading ? <Loader2 className="w-4 h-4 animate-spin" /> : <Paperclip className="w-4 h-4" />}
            </button>

            <div className="min-w-0 flex-1 rounded-xl border border-slate-800 bg-[#0b0e14] focus-within:border-indigo-500/70 transition">
              <textarea
                ref={textareaRef}
                rows={1}
                enterKeyHint="enter"
                value={draft}
                onChange={(e) => {
                  const el = e.target
                  handleDraftChange(el.value, el.selectionStart)
                  el.style.height = 'auto'
                  el.style.height = `${Math.min(el.scrollHeight, 144)}px`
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
                onPaste={handlePaste}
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
                      setActiveMention(null)
                      return
                    }
                  }
                  if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
                    e.preventDefault()
                    handleSend()
                  }
                }}
                placeholder={
                  hasWorkingHere
                    ? '输入内容（回车换行，点发送或 ⌘/Ctrl+Enter）…'
                    : isMasterDm
                    ? `给 ${dmIdentity?.displayName || '专家'} 发私聊… 回车换行`
                    : '发消息… 回车换行，输入 @ 召唤专家'
                }
                className="w-full resize-none bg-transparent px-3.5 py-2.5 text-sm leading-5 text-slate-100 placeholder-slate-500 outline-none max-h-36 overflow-y-auto"
              />
            </div>

            {hasWorkingHere && (
              <button
                type="button"
                onClick={() => setSteerMode((v) => !v)}
                className={`inline-flex items-center gap-1 rounded-xl border px-3 py-2.5 text-xs font-medium transition shrink-0 cursor-pointer ${
                  steerMode
                    ? 'border-amber-400/50 bg-amber-500/20 text-amber-200'
                    : 'border-slate-800 bg-[#0b0e14] text-slate-400 hover:text-slate-200'
                }`}
                title="中段插嘴（实时注入正在执行的专家）"
              >
                <Zap className="w-3.5 h-3.5" />
                <span className="hidden md:inline">插嘴</span>
              </button>
            )}

            <button
              type="submit"
              aria-label={hasWorkingHere && steerMode ? '注入' : '发送'}
              disabled={sending || (!draft.trim() && attachments.length === 0)}
              className={`inline-flex items-center justify-center gap-1.5 rounded-xl px-4 py-2.5 text-sm font-medium text-white transition shrink-0 cursor-pointer disabled:opacity-40 ${
                hasWorkingHere && steerMode
                  ? 'bg-amber-500 hover:bg-amber-400 text-slate-950'
                  : 'bg-indigo-500 hover:bg-indigo-400'
              }`}
            >
              <Send className="w-4 h-4" />
              <span className="hidden md:inline">{hasWorkingHere && steerMode ? '注入' : '发送'}</span>
            </button>
          </form>
        </div>
      )}

      {/* Image Lightbox */}
      {lightboxUrl && (
        <div
          className="fixed inset-0 z-50 bg-black/85 backdrop-blur-sm flex items-center justify-center p-4"
          onClick={() => setLightboxUrl(null)}
        >
          <button
            type="button"
            onClick={() => setLightboxUrl(null)}
            className="absolute top-4 right-4 p-2 rounded-full bg-slate-900/90 text-slate-200 hover:bg-slate-800 cursor-pointer"
          >
            <X className="w-5 h-5" />
          </button>
          <img
            src={lightboxUrl}
            alt="Preview"
            className="max-h-[90vh] max-w-[92vw] rounded-xl shadow-2xl object-contain"
            onClick={(e) => e.stopPropagation()}
          />
        </div>
      )}
    </div>
  )
}
