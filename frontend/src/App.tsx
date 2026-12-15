import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react'
import {
  BellOff,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Eye,
  Hash,
  Inbox,
  LogOut,
  MessageCircle,
  MessageSquarePlus,
  PauseCircle,
  PlayCircle,
  Plus,
  RefreshCw,
  Search,
  Server,
  Sparkles,
  Users,
  Wifi,
  WifiOff,
  X,
} from 'lucide-react'
import { api } from './api'
import { agentDisplayName, formatAgentTitle } from './agentIdentity'
import {
  DM_GROUP_STATUS_META,
  groupDmChannelsByProject,
  loadCollapsedDmProjects,
  saveCollapsedDmProjects,
} from './dmGroups'
import { countChatsTabUnread, countTopicsTabUnread, unreadBadgeProps, unreadDividerId } from './unreadBadges'
import { useAgentRoster } from './useAgentRoster'
import { useReadState } from './useReadState'
import { transport, type TransportSnapshot } from './transport'
import { AuthGate } from './components/AuthGate'
import { ChatAgentAvatar } from './components/AgentAvatar'
import { useAvatarPreview } from './components/AvatarPreview'
import { useSharedFilePreview } from './components/SharedFilePreview'
import { AgentIdentity } from './components/AgentIdentity'
import { DecisionInbox } from './components/DecisionInbox'
import { NewTopicModal } from './components/NewTopicModal'
import { SearchModal } from './components/SearchModal'
import { TeamOpsView } from './components/TeamOpsView'
import { TopicStage } from './components/TopicStage'
import { RolloverDialog, type RolloverTarget } from './components/TopicRollover'
import type {
  AuthStatus,
  Channel,
  Decision,
  Message,
  QuotaSnapshot,
  SystemState,
  Topic,
  WsEnvelope,
} from './types'

type ConversationTab = 'chats' | 'topics'
type NavSection = ConversationTab | 'inbox' | 'team'
type ConversationSelection = { channelId: number; topicId: number | null }
const SPLIT_PANE_QUERY = '(min-width: 600px)'

function fmtRelative(ts: number): string {
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - ts))
  if (diff < 60) return '刚刚'
  if (diff < 3600) return `${Math.floor(diff / 60)}m`
  if (diff < 86400) return `${Math.floor(diff / 3600)}h`
  return `${Math.floor(diff / 86400)}d`
}

function isDirectChannel(ch: Channel | null | undefined): boolean {
  return !!ch && (ch.kind === 'group' || ch.kind === 'dm' || ch.kind === 'agent_dm')
}

const NO_TOPICS: Topic[] = []

function UnreadBadge({ channel, count, className }: {
  channel: Channel | null
  count: number
  className: string
}) {
  const badge = unreadBadgeProps(channel)
  return (
    <span title={badge.title} className={`shrink-0 whitespace-nowrap rounded-full py-0.5 font-bold tabular-nums ${className} ${badge.className}`}>
      {count}
    </span>
  )
}

function linkedTopicId() {
  const hash = window.location.hash.match(/^#\/topic\/(\d+)$/)
  const value = hash?.[1] ?? new URLSearchParams(window.location.search).get('topic')
  return value && /^\d+$/.test(value) ? Number(value) : null
}

export default function App() {
  const { closeAvatarPreview, isAvatarPreviewOpen } = useAvatarPreview()
  const { closeSharedFilePreview, isSharedFilePreviewOpen } = useSharedFilePreview()
  const [auth, setAuth] = useState<AuthStatus | null>(null)
  const [bootError, setBootError] = useState('')

  const [section, setSection] = useState<NavSection>('chats')
  const visibleView = useRef<{ channelId: number | null; topicId: number | null }>({ channelId: null, topicId: null })
  const { channels, addChannel, topicLists, refreshChannels, refreshTopics, updateTopic: updateTopicList, messageArrived,
    receiveRead, markRead } = useReadState(visibleView)
  const [activeChannelId, setActiveChannelId] = useState<number | null>(null)
  const topics = (activeChannelId !== null && topicLists.get(activeChannelId)) || NO_TOPICS
  const [selectedTopic, setSelectedTopic] = useState<{ channelId: number; topicId: number } | null>(null)
  const [streamTopic, setStreamTopic] = useState<Topic | null>(null)
  const [openingLink, setOpeningLink] = useState(() => !!linkedTopicId())
  const activeChannel = channels.find((c) => c.id === activeChannelId) ?? null
  const direct = isDirectChannel(activeChannel)
  const chosenTopicId = selectedTopic?.channelId === activeChannelId ? selectedTopic?.topicId : null
  const streamTopicId = streamTopic?.channel_id === activeChannelId ? streamTopic?.id : activeChannel?.default_topic_id
  const activeTopicId = chosenTopicId ?? (direct ? streamTopicId : topics[0]?.id) ?? null
  const [historyTopics, setHistoryTopics] = useState<Topic[]>([])
  const [activeTopicMeta, setActiveTopicMeta] = useState<Topic | null>(null)
  const [entryTopic, setEntryTopic] = useState<Topic | null>(null)
  const [topicFilter, setTopicFilter] = useState<'all' | 'unread' | 'open'>('all')
  const [messages, setMessages] = useState<Message[]>([])
  const [hasMoreMessages, setHasMoreMessages] = useState(false)
  const [loadingOlder, setLoadingOlder] = useState(false)
  const [loadingChat, setLoadingChat] = useState(false)
  const [totalMessages, setTotalMessages] = useState(0)
  const { agents, firstSyncSettled, syncAgents, updateAgent, updateAgentStatus } = useAgentRoster()
  const [decisions, setDecisions] = useState<Decision[]>([])
  const [systemState, setSystemState] = useState<SystemState | null>(null)
  const [quotas, setQuotas] = useState<QuotaSnapshot | null>(null)
  const [wsOnline, setWsOnline] = useState(false)
  const [net, setNet] = useState<TransportSnapshot>(() => transport.getSnapshot())
  const [initialBuild, setInitialBuild] = useState<string>('')
  const [hotUpdateReady, setHotUpdateReady] = useState(false)
  const [apkUpdate, setApkUpdate] = useState<{ version: string; downloadUrl: string } | null>(null)
  const [installingApk, setInstallingApk] = useState(false)

  useEffect(() => transport.subscribe(setNet), [])

  // Modals
  const [searchOpen, setSearchOpen] = useState(false)
  const [newChannelOpen, setNewChannelOpen] = useState(false)
  const [newChannelForm, setNewChannelForm] = useState({
    name: '',
    slug: '',
    description: '',
    kind: 'group' as 'group' | 'public' | 'quiet_sync',
  })
  const [newTopicOpen, setNewTopicOpen] = useState(false)
  const [rollover, setRollover] = useState<RolloverTarget | null>(null)
  const [newTopicForm, setNewTopicForm] = useState({ title: '', content: '' })
  const [draftTick, setDraftTick] = useState(0)
  const [collapsedDmProjects, setCollapsedDmProjects] = useState<Record<string, boolean>>(() =>
    loadCollapsedDmProjects()
  )
  const toggleDmProject = useCallback((project: string) => {
    setCollapsedDmProjects((prev) => {
      const next = { ...prev, [project]: !prev[project] }
      saveCollapsedDmProjects(next)
      return next
    })
  }, [])

  useEffect(() => {
    const onDraft = () => setDraftTick((v) => v + 1)
    window.addEventListener('agora-draft-changed', onDraft)
    return () => window.removeEventListener('agora-draft-changed', onDraft)
  }, [])

  useEffect(() => {
    if (activeChannelId == null) return
    try {
      const saved = localStorage.getItem(`agora_draft_new_topic_${activeChannelId}`)
      if (saved) {
        const parsed = JSON.parse(saved)
        setNewTopicForm({ title: parsed.title || '', content: parsed.content || '' })
        return
      }
    } catch {
      // ignore
    }
    setNewTopicForm({ title: '', content: '' })
  }, [activeChannelId])

  function updateNewTopicForm(patch: Partial<{ title: string; content: string }>) {
    setNewTopicForm((prev) => {
      const next = { ...prev, ...patch }
      if (activeChannelId != null) {
        try {
          if (next.title || next.content) {
            localStorage.setItem(`agora_draft_new_topic_${activeChannelId}`, JSON.stringify(next))
          } else {
            localStorage.removeItem(`agora_draft_new_topic_${activeChannelId}`)
          }
        } catch {
          // ignore
        }
      }
      return next
    })
  }

  // Compact screens drill into the same detail pane that stays mounted when unfolded.
  const [mobileShowDetail, setMobileShowDetail] = useState(false)

  const activeChannelIdRef = useRef<number | null>(null)
  const activeTopicIdRef = useRef<number | null>(null)
  const channelsRef = useRef<Channel[]>([])
  const messagesRef = useRef<Message[]>([])
  const loadingOlderRef = useRef(false)
  // Client-side SWR cache: 0ms instant switching + zero stale chat bleed + live WS sync
  const streamCacheRef = useRef<
    Map<
      number,
      {
        channel: Channel
        topic: Topic
        messages: Message[]
        history_topics: Topic[]
        has_more: boolean
        total_messages: number
      }
    >
  >(new Map())
  const topicCacheRef = useRef<
    Map<
      number,
      {
        topic: Topic
        channel: Channel
        messages: Message[]
        has_more: boolean
        total_messages: number
      }
    >
  >(new Map())
  // Returning to a cached topic must not briefly offer rollover a second time.
  const updateTopic = useCallback((topic: Topic) => {
    updateTopicList(topic)
    const cached = topicCacheRef.current.get(topic.id)
    if (cached) topicCacheRef.current.set(topic.id, { ...cached, topic })
  }, [updateTopicList])
  const [splitPane, setSplitPane] = useState(() => window.matchMedia(SPLIT_PANE_QUERY).matches)
  const [pageVisible, setPageVisible] = useState(() => !document.hidden)
  useEffect(() => {
    const media = window.matchMedia(SPLIT_PANE_QUERY)
    const resize = () => {
      setSplitPane(media.matches)
      if (!media.matches && activeTopicIdRef.current !== null) setMobileShowDetail(true)
    }
    const visibility = () => setPageVisible(!document.hidden)
    media.addEventListener('change', resize)
    document.addEventListener('visibilitychange', visibility)
    return () => {
      media.removeEventListener('change', resize)
      document.removeEventListener('visibilitychange', visibility)
    }
  }, [])
  const detailOnly = !splitPane && mobileShowDetail && (section === 'chats' || section === 'topics')
  const paneOpen = auth?.authenticated && (splitPane || detailOnly) &&
    (direct ? section === 'chats' : section === 'topics')
  const paneChannelId = paneOpen ? activeChannel?.id ?? null : null
  const paneTopicId = paneChannelId !== null ? activeTopicId : null
  // Only a fresh mark_read=false response can establish the entry watermark.
  // A cached pane can already be on screen, including behind the mobile list.
  useEffect(() => {
    setEntryTopic(previous => previous?.id === paneTopicId ? previous : null)
  }, [paneTopicId])
  const captureEntry = useCallback((topic: Topic) => {
    // A deep link to the current stream may load the same topic a second time.
    setEntryTopic(previous => previous?.id === topic.id ? previous : topic)
  }, [])
  const detailVisible =
    pageVisible && !openingLink && !searchOpen && !newTopicOpen && !newChannelOpen && !rollover &&
    !isAvatarPreviewOpen && !isSharedFilePreviewOpen
  const visibleChannelId = detailVisible && entryTopic?.id === paneTopicId ? paneChannelId : null
  const visibleTopicId = visibleChannelId !== null ? activeTopicId : null
  visibleView.current = { channelId: visibleChannelId, topicId: visibleTopicId }
  const chosenTopicRef = useRef(selectedTopic)
  chosenTopicRef.current = selectedTopic
  activeChannelIdRef.current = activeChannelId
  activeTopicIdRef.current = activeTopicId
  channelsRef.current = channels
  messagesRef.current = messages

  // The bottom tabs share one detail pane. Restore each tab's own channel and optional topic.
  const lastConversation = useRef<Partial<Record<ConversationTab, ConversationSelection>>>({})
  useEffect(() => {
    const tab = direct ? 'chats' : 'topics'
    if (tab === section && activeChannelId !== null) {
      lastConversation.current[tab] = { channelId: activeChannelId, topicId: chosenTopicId ?? null }
    }
  }, [section, activeChannelId, direct, chosenTopicId])

  const openConversationTab = useCallback((tab: ConversationTab) => {
    setMobileShowDetail(false)
    setSection(tab)
    const candidates = channelsRef.current.filter((ch) => isDirectChannel(ch) === (tab === 'chats'))
    if (candidates.some((ch) => ch.id === activeChannelIdRef.current)) return
    const previous = lastConversation.current[tab]
    const channel = candidates.find((ch) => ch.id === previous?.channelId) ?? candidates[0]
    if (!channel) return
    setActiveChannelId(channel.id)
    setSelectedTopic(previous?.channelId === channel.id && previous.topicId !== null
      ? { channelId: channel.id, topicId: previous.topicId } : null)
  }, [])

  // Preserve WS changes that arrive while a stream or topic snapshot is in flight.
  const pendingMessageLoads = useRef(new Set<WsEnvelope[]>())
  const loadWithLiveMessages = useCallback(async <T extends { topic: Topic; messages: Message[]; total_messages?: number },>(
    load: () => Promise<T>
  ): Promise<T> => {
    const changes: WsEnvelope[] = []
    pendingMessageLoads.current.add(changes)
    try {
      const result = await load()
      if (!changes.length) return result
      const rows = new Map(result.messages.map((m) => [m.id, m]))
      for (const { type, payload } of changes) {
        if (payload.topic_id !== result.topic.id) continue
        if (type === 'message.deleted') rows.delete(payload.id)
        else if (type === 'message.created' || rows.has(payload.id)) rows.set(payload.id, payload)
      }
      const messages = [...rows.values()].sort((a, b) => a.id - b.id)
      const total = result.total_messages ?? result.messages.length
      return { ...result, messages, total_messages: total + messages.length - result.messages.length }
    } finally {
      pendingMessageLoads.current.delete(changes)
    }
  }, [])

  const saveStreamCache = useCallback(
    (res: {
      channel: Channel
      topic: Topic
      messages: Message[]
      history_topics?: Topic[]
      has_more?: boolean
      total_messages?: number
    }) => {
      const entry = {
        channel: res.channel,
        topic: res.topic,
        messages: res.messages,
        history_topics: res.history_topics || [],
        has_more: !!res.has_more,
        total_messages: res.total_messages ?? res.messages.length,
      }
      streamCacheRef.current.set(res.channel.id, entry)
      topicCacheRef.current.set(res.topic.id, {
        topic: res.topic,
        channel: res.channel,
        messages: res.messages,
        has_more: entry.has_more,
        total_messages: entry.total_messages,
      })
    },
    []
  )

  const saveTopicCache = useCallback(
    (res: {
      topic: Topic
      channel: Channel
      messages: Message[]
      has_more?: boolean
      total_messages?: number
    }) => {
      const entry = {
        topic: res.topic,
        channel: res.channel,
        messages: res.messages,
        has_more: !!res.has_more,
        total_messages: res.total_messages ?? res.messages.length,
      }
      topicCacheRef.current.set(res.topic.id, entry)
      const sc = streamCacheRef.current.get(res.channel.id)
      if (sc && sc.topic.id === res.topic.id) {
        streamCacheRef.current.set(res.channel.id, {
          ...sc,
          topic: res.topic,
          channel: res.channel,
          messages: res.messages,
          has_more: entry.has_more,
          total_messages: entry.total_messages,
        })
      }
    },
    []
  )

  // Expose native Android back-button handler:
  // closes overlays/modals -> exits chat detail to list -> returns to primary 'chats' tab -> false (moveTaskToBack)
  useEffect(() => {
    const win = window as any
    win.__agoraHandleBack = () => {
      if (closeSharedFilePreview()) return true
      if (closeAvatarPreview()) return true
      if (rollover) {
        if (!rollover.busy) setRollover(null)
        return true
      }
      if (typeof win.__agoraStageBack === 'function' && win.__agoraStageBack()) {
        return true
      }
      if (searchOpen) {
        setSearchOpen(false)
        return true
      }
      if (newChannelOpen) {
        setNewChannelOpen(false)
        return true
      }
      if (newTopicOpen) {
        if (typeof win.__agoraNewTopicBack === 'function' && win.__agoraNewTopicBack()) {
          return true
        }
        setNewTopicOpen(false)
        return true
      }
      if (detailOnly) {
        setMobileShowDetail(false)
        return true
      }
      if (section !== 'chats') {
        openConversationTab('chats')
        return true
      }
      return false
    }
    return () => {
      delete win.__agoraHandleBack
    }
  }, [closeSharedFilePreview, closeAvatarPreview, searchOpen, newChannelOpen, newTopicOpen, rollover, detailOnly, section, openConversationTab])

  const refreshAuth = useCallback(async () => {
    try {
      const st = await api.authStatus()
      setAuth(st)
      setBootError('')
    } catch (err: any) {
      setBootError(err?.message || '无法连接 Agora 后端服务')
    }
  }, [])

  useEffect(() => {
    refreshAuth()
  }, [refreshAuth])

  const loadWorkspace = useCallback(async () => {
    syncAgents()
    const [chs, decs, sys] = await Promise.all([
      refreshChannels(),
      api.listDecisions('all'),
      api.systemState(),
    ])
    setDecisions(decs)
    setSystemState(sys)
    api.getQuotas().then(setQuotas).catch(() => {})
    const buildId = (sys as any)?.frontend_build
    if (buildId) {
      setInitialBuild((prev) => {
        if (prev && prev !== buildId) setHotUpdateReady(true)
        return prev || buildId
      })
    }
    try {
      const nativeVer = window.AgoraNative?.getAppVersion?.()
      if (nativeVer) {
        api
          .latestReleases()
          .then((rels) => {
            const latest = (rels.android?.version || '').replace(/^v/i, '')
            if (rels.android?.available && latest && latest !== nativeVer.replace(/^v/i, '')) {
              setApkUpdate({ version: rels.android.version, downloadUrl: rels.android.download_url })
            }
          })
          .catch(() => {})
      }
    } catch {
      // ignore
    }
    // Silently warm cache for top direct chats so even the first switch is 0ms instant
    const warmTargets = chs.filter((c) => isDirectChannel(c)).slice(0, 6)
    warmTargets.forEach((c) => {
      if (streamCacheRef.current.has(c.id)) return
      loadWithLiveMessages(() => api.getChannelStream(c.id, { limit: 30 }))
        .then((res) => saveStreamCache(res))
        .catch(() => {})
    })
  }, [saveStreamCache, loadWithLiveMessages, refreshChannels, syncAgents])

  const loadOnFirstConnection = useRef<(() => void) | null>(null)
  useEffect(() => {
    if (!auth?.authenticated) return
    let cancelled = false
    Promise.all([api.getTransportToken(), api.getDualLinkEndpoints()])
      .then(([tokRes, epRes]) => {
        if (cancelled) return
        if (tokRes.session_token) transport.setSessionToken(tokRes.session_token)
        transport.updateEndpoints(epRes)
        transport.probeBestEndpoint()
      })
      .catch(() => {})
    // Subscribe before taking the initial snapshots when possible. HTTP still
    // boots the workspace if the socket is slow or unavailable.
    const load = () => {
      if (loadOnFirstConnection.current !== load) return
      loadOnFirstConnection.current = null
      void loadWorkspace().catch(() => {})
    }
    loadOnFirstConnection.current = load
    const fallback = window.setTimeout(load, 150)

    const onOnline = () => transport.probeBestEndpoint()
    window.addEventListener('online', onOnline)
    const reprobeTimer = setInterval(() => {
      const snap = transport.getSnapshot()
      if (snap.mode === 'auto' && snap.activeLink === 'tailscale' && snap.ipv6Url) {
        transport.probeBestEndpoint()
      }
    }, 60_000)
    return () => {
      cancelled = true
      window.clearTimeout(fallback)
      loadOnFirstConnection.current = null
      window.removeEventListener('online', onOnline)
      clearInterval(reprobeTimer)
    }
  }, [auth?.authenticated, loadWorkspace])

  // Deep link support (#/topic/<id> or ?topic=<id>)
  useEffect(() => {
    if (!auth?.authenticated) return
    let request = 0
    const openFromUrl = () => {
      const current = ++request
      const tid = linkedTopicId()
      setOpeningLink(!!tid)
      if (!tid) return
      loadWithLiveMessages(() => api.getTopic(tid, { limit: 30 })).then((res) => {
        if (current !== request) return
        saveTopicCache(res)
        setSection(isDirectChannel(res.channel) ? 'chats' : 'topics')
        setActiveChannelId(res.channel.id)
        setSelectedTopic({ channelId: res.channel.id, topicId: res.topic.id })
        setMobileShowDetail(true)
      }).catch(() => {}).finally(() => {
        if (current === request) setOpeningLink(false)
      })
    }
    openFromUrl()
    window.addEventListener('hashchange', openFromUrl)
    return () => {
      request++
      window.removeEventListener('hashchange', openFromUrl)
    }
  }, [auth?.authenticated, saveTopicCache, loadWithLiveMessages])

  useEffect(() => {
    if (openingLink || activeChannelId !== null || !channels.length) return
    const first = channels.find((ch) => ch.kind === 'group') ?? channels.find((ch) => ch.kind === 'dm') ?? channels[0]
    setActiveChannelId(first.id)
    // The channel list can finish loading while Master is already editing a project charter.
    setSection(current => current === 'team' || current === 'inbox'
      ? current
      : isDirectChannel(first) ? 'chats' : 'topics')
  }, [openingLink, activeChannelId, channels])

  // Keep a forum selection when another topic moves to the top of its list.
  useEffect(() => {
    if (!direct && chosenTopicId == null && activeChannelId !== null && activeTopicId !== null) {
      setSelectedTopic({ channelId: activeChannelId, topicId: activeTopicId })
    }
  }, [direct, chosenTopicId, activeChannelId, activeTopicId])

  // A direct-channel entry clears its history once. Subsequent live reads are scoped to the displayed topic.
  const lastReadView = useRef<{ channelId: number; topicId: number | null } | null>(null)
  useEffect(() => {
    const previous = lastReadView.current
    if (visibleChannelId === null || document.hidden) {
      // Returning to an already-open pane should only acknowledge the topic now on screen.
      lastReadView.current = previous && previous.channelId === paneChannelId ? { ...previous, topicId: null } : null
      return
    }
    if (direct && previous?.channelId !== visibleChannelId) {
      void markRead(visibleChannelId, null)
    } else if (visibleTopicId !== null &&
      (previous?.channelId !== visibleChannelId || previous.topicId !== visibleTopicId)) {
      void markRead(visibleChannelId, visibleTopicId)
    }
    lastReadView.current = { channelId: visibleChannelId, topicId: visibleTopicId }
  }, [paneChannelId, visibleChannelId, visibleTopicId, direct, markRead])

  useEffect(() => {
    if (auth?.authenticated && activeChannelId !== null && activeChannel && !direct) {
      setHistoryTopics([])
      void refreshTopics(activeChannelId).catch(() => {})
    }
  }, [auth?.authenticated, activeChannelId, activeChannel?.kind, direct, refreshTopics])

  // Revalidate the stream on every pane entry, including a mobile reopen of the same chat.
  useEffect(() => {
    if (!direct || paneChannelId === null) return
    let cancelled = false

    type Stream = NonNullable<ReturnType<typeof streamCacheRef.current.get>>
    const showStream = (entry: Stream) => {
      setStreamTopic(entry.topic)
      setHistoryTopics(entry.history_topics)
      const choice = chosenTopicRef.current
      if (choice?.channelId === paneChannelId && choice.topicId !== entry.topic.id) return
      setActiveTopicMeta(entry.topic)
      setMessages(entry.messages)
      setHasMoreMessages(entry.has_more)
      setTotalMessages(entry.total_messages)
      setLoadingChat(false)
    }
    const cached = streamCacheRef.current.get(paneChannelId)
    if (cached) showStream(cached)
    else {
      setHistoryTopics([])
      setLoadingChat(true)
    }

    loadWithLiveMessages(() => api.getChannelStream(paneChannelId, { limit: 30 })).then((res) => {
      if (cancelled) return
      saveStreamCache(res)
      showStream(streamCacheRef.current.get(paneChannelId)!)
      if (chosenTopicRef.current?.channelId !== paneChannelId) captureEntry(res.topic)
    }).catch(() => { if (!cancelled) setLoadingChat(false) })
    return () => { cancelled = true }
  }, [paneChannelId, direct, captureEntry, saveStreamCache, loadWithLiveMessages])

  const loadSpecificTopic = (topicId: number) => {
    if (activeChannelId !== null) setSelectedTopic({ channelId: activeChannelId, topicId })
  }

  const loadOlderMessages = useCallback(async () => {
    const tid = activeTopicIdRef.current
    const cur = messagesRef.current
    if (tid == null || cur.length === 0 || loadingOlderRef.current) return
    loadingOlderRef.current = true
    setLoadingOlder(true)
    try {
      const oldestId = cur[0].id
      const res = await api.getTopicMessages(tid, { limit: 30, before_id: oldestId })
      if (activeTopicIdRef.current !== tid) return
      setMessages((prev) => {
        const seen = new Set(prev.map((m) => m.id))
        const older = res.messages.filter((m) => !seen.has(m.id))
        const merged = [...older, ...prev]
        const tc = topicCacheRef.current.get(tid)
        if (tc) {
          topicCacheRef.current.set(tid, {
            ...tc,
            messages: merged,
            has_more: !!res.has_more,
            total_messages: res.total_messages,
          })
          const sc = streamCacheRef.current.get(tc.channel.id)
          if (sc && sc.topic.id === tid) {
            streamCacheRef.current.set(tc.channel.id, {
              ...sc,
              messages: merged,
              has_more: !!res.has_more,
              total_messages: res.total_messages,
            })
          }
        }
        return merged
      })
      setHasMoreMessages(!!res.has_more)
      setTotalMessages(res.total_messages)
    } catch {
      // ignore
    } finally {
      loadingOlderRef.current = false
      setLoadingOlder(false)
    }
  }, [])

  useEffect(() => {
    if (paneTopicId === null) return
    if (direct && chosenTopicId == null) return // the default direct stream is loaded above
    let cancelled = false
    const cached = topicCacheRef.current.get(paneTopicId)
    if (cached) {
      setActiveTopicMeta(cached.topic)
      setMessages(cached.messages)
      setHasMoreMessages(cached.has_more)
      setTotalMessages(cached.total_messages)
      setLoadingChat(false)
    } else {
      setActiveTopicMeta(null)
      setMessages([])
      setHasMoreMessages(false)
      setTotalMessages(0)
      setLoadingChat(true)
    }
    loadWithLiveMessages(() => api.getTopic(paneTopicId, { limit: 30 }))
      .then((res) => {
        saveTopicCache(res)
        if (cancelled) return
        captureEntry(res.topic)
        setActiveTopicMeta(res.topic)
        setMessages(res.messages)
        setHasMoreMessages(!!res.has_more)
        setTotalMessages(res.total_messages ?? res.messages.length)
        setLoadingChat(false)
      })
      .catch(() => {
        if (!cancelled) setLoadingChat(false)
      })
    return () => {
      cancelled = true
    }
  }, [paneTopicId, direct, direct && chosenTopicId != null, captureEntry, saveTopicCache, loadWithLiveMessages])

  // Cmd+K shortcut
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        setSearchOpen((v) => !v)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  // WebSocket real-time event loop
  const socketConnectedBefore = useRef(false)
  useEffect(() => {
    if (!auth?.authenticated) return
    let closed = false
    let ws: WebSocket | null = null
    let timer: any = null
    const completedMessages = new Set<number>()

    function connect() {
      if (closed) return
      const targetUrl = transport.getWebSocketUrl()
      ws = new WebSocket(targetUrl)
      ws.onopen = () => {
        setWsOnline(true)
        const reconnecting = socketConnectedBefore.current
        socketConnectedBefore.current = true
        syncAgents()
        if (loadOnFirstConnection.current) loadOnFirstConnection.current()
        else void refreshChannels(true).catch(() => {})
        const current = channelsRef.current.find((ch) => ch.id === activeChannelIdRef.current)
        if (current && !isDirectChannel(current)) void refreshTopics(current.id, reconnecting).catch(() => {})
      }
      ws.onclose = (ev) => {
        setWsOnline(false)
        if (ev.code === 4401) {
          refreshAuth()
          return
        }
        if (!closed) {
          if (targetUrl.includes('session_token=')) {
            transport.fallbackToTailscale('IPv6 WebSocket 断开，已自动切回 Tailscale')
          }
          timer = setTimeout(connect, 2000)
        }
      }
      ws.onerror = () => {
        ws?.close()
      }
      ws.onmessage = (ev) => {
        try {
          const msg: WsEnvelope = JSON.parse(ev.data)
          handleWsEvent(msg)
        } catch {
          // ignore
        }
      }
    }

    function handleMessageRead(message: Message) {
      if (message.sender_type === 'boss' || message.status === 'streaming' || completedMessages.has(message.id)) return
      // Reactions and repeated terminal updates share the same message.updated event.
      completedMessages.add(message.id)
      if (completedMessages.size > 512) completedMessages.delete(completedMessages.values().next().value!)
      const channelId = activeChannelIdRef.current
      const visible = !document.hidden && visibleView.current.topicId === message.topic_id && channelId !== null
      const owner = visible ? channelId : topicCacheRef.current.get(message.topic_id)?.channel.id
      messageArrived(message, owner, channelsRef.current)
      if (visible) {
        void markRead(channelId, message.topic_id, message.id)
      } else {
        void refreshChannels(true).catch(() => {})
      }
    }

    function handleWsEvent(ev: WsEnvelope) {
      const p = ev.payload
      if (ev.type === 'message.created' || ev.type === 'message.updated' || ev.type === 'message.deleted') {
        for (const changes of pendingMessageLoads.current) changes.push(ev)
      }
      switch (ev.type) {
        case 'system.state':
          setSystemState((prev) =>
            prev
              ? {
                  ...prev,
                  global_paused: p.global_paused ?? prev.global_paused,
                  runtime_mode: p.runtime_mode ?? prev.runtime_mode,
                }
              : prev
          )
          break
        case 'channel.created':
          addChannel(p)
          syncAgents()
          break
        case 'channel.read':
          receiveRead(p.channel_id, p.topic_id, !isDirectChannel(channelsRef.current.find((ch) => ch.id === p.channel_id)))
          break
        case 'topic.created':
        case 'topic.updated':
          updateTopic(p)
          if (p.channel_id === activeChannelIdRef.current) {
            setHistoryTopics((prev) => {
              if (!prev.length) return prev
              const rest = prev.filter((t) => t.id !== p.id)
              return [p, ...rest].sort((a, b) => b.last_activity_at - a.last_activity_at)
            })
          }
          if (p.id === activeTopicIdRef.current) {
            setActiveTopicMeta(p)
            setTotalMessages(p.message_count)
          }
          break
        case 'message.created': {
          // Keep background caches live so switching chats is always 0ms fresh
          const tc = topicCacheRef.current.get(p.topic_id)
          if (tc && !tc.messages.some((m) => m.id === p.id)) {
            const nextMsgs = [...tc.messages, p]
            const nextTotal = tc.total_messages + 1
            topicCacheRef.current.set(p.topic_id, { ...tc, messages: nextMsgs, total_messages: nextTotal })
            const sc = streamCacheRef.current.get(tc.channel.id)
            if (sc && sc.topic.id === p.topic_id) {
              streamCacheRef.current.set(tc.channel.id, { ...sc, messages: nextMsgs, total_messages: nextTotal })
            }
          }
          if (p.topic_id === activeTopicIdRef.current) {
            setMessages((prev) => {
              if (prev.some((m) => m.id === p.id)) return prev
              setTotalMessages((t) => t + 1)
              return [...prev, p]
            })
          }
          handleMessageRead(p)
          break
        }
        case 'message.updated': {
          const tc = topicCacheRef.current.get(p.topic_id)
          if (tc) {
            const nextMsgs = tc.messages.map((m) => (m.id === p.id ? p : m))
            topicCacheRef.current.set(p.topic_id, { ...tc, messages: nextMsgs })
            const sc = streamCacheRef.current.get(tc.channel.id)
            if (sc && sc.topic.id === p.topic_id) {
              streamCacheRef.current.set(tc.channel.id, { ...sc, messages: nextMsgs })
            }
          }
          if (p.topic_id === activeTopicIdRef.current) {
            setMessages((prev) => prev.map((m) => (m.id === p.id ? p : m)))
          }
          handleMessageRead(p)
          break
        }
        case 'message.deleted': {
          // A peer acknowledged the triggering message and finished without a text reply.
          const cached = topicCacheRef.current.get(p.topic_id)
          if (cached) {
            const messages = cached.messages.filter((m) => m.id !== p.id)
            saveTopicCache({
              ...cached,
              messages,
              total_messages: Math.max(0, cached.total_messages - (cached.messages.length - messages.length)),
            })
          }
          if (p.topic_id === activeTopicIdRef.current) {
            setMessages((prev) => prev.filter((m) => m.id !== p.id))
          }
          break
        }
        case 'agent.updated':
          updateAgent(p)
          break
        case 'agent.presence':
          updateAgentStatus(p.agent_id, { presence: p.presence })
          break
        case 'agent.status':
          updateAgentStatus(p.agent_id, {
            status: p.status,
            presence: p.presence ?? (p.status === 'working' || p.status === 'error' ? p.status : 'idle'),
            current_task: p.current_task ?? '',
            active_topic_id: p.active_topic_id ?? null,
            started_at: p.started_at ?? null,
          })
          break
        case 'agent.trace':
          if (p.topic_id === activeTopicIdRef.current) {
            setMessages((prev) =>
              prev.map((m) =>
                m.id === p.message_id ? { ...m, traces: [...(m.traces || []), p.trace] } : m
              )
            )
          }
          break
        case 'decision.created':
          setDecisions((prev) => (prev.some((d) => d.id === p.id) ? prev : [p, ...prev]))
          break
        case 'decision.updated':
          setDecisions((prev) => prev.map((d) => (d.id === p.id ? p : d)))
          break
        case 'app.updated':
          if (p?.frontend_build) setHotUpdateReady(true)
          break
        case 'quota.updated':
          if (p && Array.isArray(p.cards)) setQuotas(p)
          break
        case 'ping':
          ws?.send(JSON.stringify({ type: 'pong' }))
          break
      }
    }

    connect()
    return () => {
      closed = true
      clearTimeout(timer)
      ws?.close()
    }
  }, [auth?.authenticated, net.activeLink, net.activeBase, refreshAuth, addChannel, refreshChannels, refreshTopics,
    updateTopic, messageArrived, receiveRead, markRead, saveTopicCache, syncAgents, updateAgent, updateAgentStatus])

  const groupChannels = useMemo(() => channels.filter((c) => c.kind === 'group'), [channels])
  const forumChannels = useMemo(
    () => channels.filter((c) => c.kind === 'public' || c.kind === 'quiet_sync'),
    [channels]
  )
  const dmChannels = useMemo(() => channels.filter((c) => c.kind === 'dm'), [channels])
  const groupedDms = useMemo(
    () => groupDmChannelsByProject(dmChannels, agents, decisions),
    [dmChannels, agents, decisions]
  )
  const missingDmOwners = dmChannels.filter((c) => c.dm_agent_id && !agents.some((a) => a.id === c.dm_agent_id))
    .map((c) => c.dm_agent_id).sort().join(',')
  useEffect(() => {
    if (auth?.authenticated && firstSyncSettled && missingDmOwners) syncAgents()
  }, [auth?.authenticated, firstSyncSettled, missingDmOwners, syncAgents])
  const agentDmChannels = useMemo(() => channels.filter((c) => c.kind === 'agent_dm'), [channels])

  const chatsUnreadTotal = useMemo(
    () => countChatsTabUnread(channels),
    [channels]
  )
  const topicsUnreadTotal = useMemo(
    () => countTopicsTabUnread(forumChannels),
    [forumChannels]
  )
  const pendingDecisionsCount = useMemo(
    () => decisions.filter((d) => d.status === 'pending').length,
    [decisions]
  )
  const filteredTopics = useMemo(() => {
    if (topicFilter === 'unread') return topics.filter((t) => (t.unread_count || 0) > 0)
    if (topicFilter === 'open') return topics.filter((t) => t.status === 'open')
    return topics
  }, [topics, topicFilter])

  function selectChannel(ch: Channel, openMobileImmediately = false) {
    if (isDirectChannel(ch) && ch.id === visibleChannelId && !document.hidden) void markRead(ch.id, null)
    if (ch.id !== activeChannelId) setSelectedTopic(null)
    setActiveChannelId(ch.id)
    setSection(isDirectChannel(ch) ? 'chats' : 'topics')
    setMobileShowDetail(openMobileImmediately || isDirectChannel(ch))
  }

  function openChannelTopic(channelId: number, topicId: number) {
    const ch = channelsRef.current.find((c) => c.id === channelId)
    setSection(isDirectChannel(ch) ? 'chats' : 'topics')
    setActiveChannelId(channelId)
    setSelectedTopic({ channelId, topicId })
    setMobileShowDetail(true)
  }

  function openAgentDm(agentId: string) {
    const dm = dmChannels.find((c) => c.dm_agent_id === agentId)
    if (dm) selectChannel(dm, true)
  }

  async function handleRollover(title: string) {
    if (!rollover || rollover.busy) return
    setRollover({ ...rollover, busy: true, error: undefined })
    try {
      const { old_topic, new_topic } = await api.rolloverTopic(rollover.project, rollover.topic.id, title)
      // The HTTP response also covers a retry after a missed WebSocket event.
      updateTopic(old_topic)
      updateTopic(new_topic)
      setRollover(null)
      if (activeTopicIdRef.current === old_topic.id) openChannelTopic(new_topic.channel_id, new_topic.id)
    } catch (err) {
      setRollover({ ...rollover, busy: false, error: err instanceof Error ? err.message : '接力失败，请重试' })
    }
  }

  async function handleCreateChannel(e: FormEvent) {
    e.preventDefault()
    if (!newChannelForm.name.trim()) return
    const slug =
      newChannelForm.slug.trim() ||
      newChannelForm.name
        .trim()
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, '-')
        .replace(/^-|-$/g, '') ||
      `ch-${Date.now().toString(36)}`
    try {
      const ch = await api.createChannel({ ...newChannelForm, slug })
      addChannel(ch)
      selectChannel(ch, true)
      setNewChannelOpen(false)
      setNewChannelForm({ name: '', slug: '', description: '', kind: 'group' })
    } catch (err: any) {
      alert(err?.message || '创建失败')
    }
  }

  async function handleCreateTopic(e: FormEvent) {
    e.preventDefault()
    if (activeChannelId == null || !newTopicForm.title.trim() || !newTopicForm.content.trim()) return
    try {
      const res = await api.createTopic(activeChannelId, {
        title: newTopicForm.title.trim(),
        content: newTopicForm.content.trim(),
      })
      updateTopic(res.topic)
      setSelectedTopic({ channelId: res.topic.channel_id, topicId: res.topic.id })
      setActiveTopicMeta(res.topic)
      setMessages([res.message])
      setNewTopicOpen(false)
      updateNewTopicForm({ title: '', content: '' })
      setMobileShowDetail(true)
    } catch (err: any) {
      alert(err?.message || '创建话题失败')
    }
  }

  async function handleLogout() {
    await api.authLogout()
    await refreshAuth()
  }

  async function applyHotReload() {
    try {
      if ('caches' in window) {
        const keys = await caches.keys()
        await Promise.all(keys.map((k) => caches.delete(k)))
      }
    } catch {
      // ignore
    }
    window.location.reload()
  }

  function triggerNativeApkUpdate() {
    if (!apkUpdate) return
    const base = transport.getActiveBaseForRequest(apkUpdate.downloadUrl) || window.location.origin
    const fullUrl = `${base}${apkUpdate.downloadUrl}`
    if (window.AgoraNative?.installApk) {
      setInstallingApk(true)
      window.AgoraNative.installApk(fullUrl, transport.getSessionToken())
      setTimeout(() => setInstallingApk(false), 8000)
    } else {
      window.location.href = apkUpdate.downloadUrl
    }
  }

  if (bootError) {
    return (
      <div className="min-h-full flex items-center justify-center p-6 text-center">
        <div className="max-w-sm rounded-2xl border border-rose-500/30 bg-rose-500/10 p-6">
          <div className="text-sm font-semibold text-rose-200 mb-1">Agora 后端连接失败</div>
          <div className="text-xs text-rose-300/80 mb-4">{bootError}</div>
          <button
            type="button"
            onClick={refreshAuth}
            className="rounded-xl bg-rose-500 px-4 py-2 text-xs font-semibold text-white cursor-pointer"
          >
            重试连接
          </button>
        </div>
      </div>
    )
  }

  if (!auth) {
    return (
      <div className="min-h-full flex items-center justify-center text-xs text-slate-400">
        正在连接 Agora…
      </div>
    )
  }

  if (!auth.authenticated) {
    return <AuthGate status={auth} onAuthenticated={(next) => setAuth(next)} />
  }

  const currentTopic = activeTopicMeta?.channel_id === activeChannelId && activeTopicMeta?.id === activeTopicId ? activeTopicMeta : null
  const dividerId = unreadDividerId(entryTopic, messages)
  const showingDirectChat = section === 'chats' && isDirectChannel(activeChannel)
  const showingForumChannel = section === 'topics'
  const detailPaneClass = `${splitPane || detailOnly ? 'flex' : 'hidden'} flex-1 flex-col min-w-0 min-h-0`
  const backToList = splitPane ? undefined : () => setMobileShowDetail(false)

  function chatListRowClass(channel: Channel) {
    const spacing = splitPane ? 'gap-2 px-2.5 py-2.5' : 'gap-3 px-3.5 py-3'
    const neutral = channel.kind === 'agent_dm' ? 'bg-[#131624] border-violet-500/25' : 'bg-[#121722] border-slate-800/80'
    const color = splitPane && activeChannelId === channel.id ? 'bg-slate-800 border-indigo-500/45' : neutral
    return `w-full flex items-center rounded-xl border text-left active:bg-slate-800 cursor-pointer ${spacing} ${color}`
  }

  return (
    <div className="h-full flex flex-col md:flex-row bg-[#0c0f14] overflow-hidden relative">
      {/* Floating Hot-Update / Native OTA Pill */}
      {(hotUpdateReady || apkUpdate) && (
        <div className="fixed top-3 left-1/2 -translate-x-1/2 z-50 flex flex-wrap items-center gap-2 rounded-full border border-indigo-400/40 bg-[#151c2e]/95 px-3.5 py-1.5 shadow-2xl shadow-indigo-950/70 backdrop-blur">
          {hotUpdateReady && (
            <button
              type="button"
              onClick={applyHotReload}
              className="inline-flex items-center gap-1.5 text-xs font-medium text-indigo-200 hover:text-white cursor-pointer"
            >
              <Sparkles className="w-3.5 h-3.5 text-indigo-400" />
              <span>Agora 已热更新 · 点此秒刷新</span>
              <RefreshCw className="w-3 h-3" />
            </button>
          )}
          {apkUpdate && (
            <button
              type="button"
              disabled={installingApk}
              onClick={triggerNativeApkUpdate}
              className="inline-flex items-center gap-1.5 rounded-full bg-indigo-500 hover:bg-indigo-400 px-2.5 py-0.5 text-[11px] font-semibold text-white cursor-pointer disabled:opacity-60"
            >
              <span>{installingApk ? '正在下载安装包…' : `原生客户端 ${apkUpdate.version} · 一键升级`}</span>
            </button>
          )}
        </div>
      )}

      {/* Desktop / Z Fold7 Unfolded Left Rail */}
      <aside className="hidden md:flex md:flex-col w-60 shrink-0 border-r border-slate-800/80 bg-[#0f131c]">
        {/* Brand */}
        <div className="flex items-center gap-2.5 px-4 py-3.5 border-b border-slate-800/80">
          <img src="/agora-icon.svg" alt="Agora" className="w-8 h-8 rounded-lg" />
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-1.5">
              <span className="text-sm font-bold tracking-tight text-white">Agora</span>
              <span
                className={`rounded px-1.5 py-0.5 text-[9px] font-semibold uppercase ${
                  systemState?.runtime_mode === 'live'
                    ? 'bg-emerald-500/15 text-emerald-300'
                    : 'bg-indigo-500/15 text-indigo-300'
                }`}
              >
                {systemState?.runtime_mode || 'sandbox'}
              </span>
            </div>
            <div className="flex items-center gap-1 text-[11px] text-slate-400">
              {wsOnline ? (
                <>
                  <Wifi className="w-3 h-3 text-emerald-400 shrink-0" />
                  <button
                    type="button"
                    onClick={() => transport.probeBestEndpoint()}
                    className="truncate hover:text-slate-200 cursor-pointer"
                    title="点击重新探测 IPv6 直连速度"
                  >
                    {net.activeLink === 'ipv6'
                      ? `⚡ IPv6${net.ipv6RttMs ? ` ${net.ipv6RttMs}ms` : ' 直连'}`
                      : net.activeLink === 'local'
                      ? '本地直连'
                      : 'Tailscale'}
                  </button>
                </>
              ) : (
                <>
                  <WifiOff className="w-3 h-3 text-amber-400" />
                  <span>重连中…</span>
                </>
              )}
            </div>
          </div>
          <button
            type="button"
            onClick={() => setSearchOpen(true)}
            className="p-1.5 rounded-lg text-slate-400 hover:text-white hover:bg-slate-800 cursor-pointer"
            title="全文搜索 (⌘K)"
          >
            <Search className="w-4 h-4" />
          </button>
        </div>

        {/* Top Primary Nav */}
        <div className="p-2.5 space-y-1">
          <button
            type="button"
            onClick={() => setSection('inbox')}
            className={`w-full flex items-center gap-2.5 rounded-xl px-3 py-2 text-xs font-medium transition cursor-pointer ${
              section === 'inbox'
                ? 'bg-amber-500/15 text-amber-200 border border-amber-500/25'
                : 'text-slate-300 hover:bg-slate-800/60'
            }`}
          >
            <Inbox className="w-4 h-4 text-amber-400" />
            <span>Master 拍板台</span>
            {pendingDecisionsCount > 0 && (
              <span className="ml-auto rounded-full bg-amber-500 px-1.5 py-0.5 text-[10px] font-bold text-slate-950">
                {pendingDecisionsCount}
              </span>
            )}
          </button>

          <button
            type="button"
            onClick={() => setSection('team')}
            className={`w-full flex items-center gap-2.5 rounded-xl px-3 py-2 text-xs font-medium transition cursor-pointer ${
              section === 'team'
                ? 'bg-indigo-500/15 text-indigo-200 border border-indigo-500/25'
                : 'text-slate-300 hover:bg-slate-800/60'
            }`}
          >
            <Server className="w-4 h-4 text-sky-400" />
            <span>专家与运维台</span>
            <span className="ml-auto text-[11px] text-slate-500">{agents.length}</span>
          </button>
        </div>

        {/* 4 Distinct Channel Sections: Groups, Topic Forums, Master DMs, Agent-to-Agent Observer DMs */}
        <div className="flex-1 overflow-y-auto px-2.5 pb-3 space-y-4">
          {/* 1. Groups (QQ/Feishu direct group chats) */}
          <div>
            <div className="flex items-center justify-between px-2 mb-1">
              <span className="text-[10px] font-semibold uppercase tracking-wider text-slate-500">
                群组聊天
              </span>
              <button
                type="button"
                onClick={() => {
                  setNewChannelForm((f) => ({ ...f, kind: 'group' }))
                  setNewChannelOpen(true)
                }}
                className="text-slate-500 hover:text-slate-200 p-0.5 cursor-pointer"
                title="新建群组"
              >
                <Plus className="w-3.5 h-3.5" />
              </button>
            </div>
            <div className="space-y-0.5">
              {groupChannels.map((c) => (
                <button
                  key={c.id}
                  type="button"
                  onClick={() => selectChannel(c, true)}
                  className={`w-full flex items-center gap-2 rounded-lg px-2.5 py-1.5 text-xs transition cursor-pointer ${
                    section === 'chats' && activeChannelId === c.id
                      ? 'bg-slate-800 text-white font-medium'
                      : 'text-slate-400 hover:text-slate-200 hover:bg-slate-800/40'
                  }`}
                >
                  <Users className="w-3.5 h-3.5 text-indigo-400 shrink-0" />
                  <span className="truncate">{c.name}</span>
                  {c.unread_count > 0 && (
                    <span className="ml-auto rounded-full bg-indigo-500 px-1.5 py-0.5 text-[10px] font-bold text-white">
                      {c.unread_count}
                    </span>
                  )}
                </button>
              ))}
            </div>
          </div>

          {/* 2. Master <-> Agent 1v1 DMs */}
          <div>
            <div className="flex items-center gap-1 px-2 mb-1 text-[10px] font-semibold uppercase tracking-wider text-slate-500">
              <MessageCircle className="w-3 h-3" />
              <span>我的私聊 (1v1)</span>
            </div>
            <div className="space-y-0.5">
              {groupedDms.pinned.map(({ channel: c, agent: ag }) => (
                <button
                  key={c.id}
                  type="button"
                  onClick={() => selectChannel(c, true)}
                  className={`w-full flex items-center gap-2.5 rounded-lg px-2.5 py-2 transition cursor-pointer ${
                    section === 'chats' && activeChannelId === c.id
                      ? 'bg-slate-800'
                      : 'hover:bg-slate-800/40'
                  }`}
                >
                  <ChatAgentAvatar agent={ag} fallbackName={c.name} className="size-8 rounded-lg text-[10px]" />
                  <AgentIdentity agent={ag} fallbackName={c.name} nameClassName="text-[13px] font-semibold text-slate-100" />
                  {c.unread_count > 0 && (
                    <span className="shrink-0 whitespace-nowrap rounded-full bg-indigo-500 px-1.5 py-0.5 text-[10px] font-bold text-white">
                      {c.unread_count}
                    </span>
                  )}
                </button>
              ))}
              {groupedDms.groups.map((group) => {
                const collapsed = !!collapsedDmProjects[group.project]
                const statusMeta = group.status ? DM_GROUP_STATUS_META[group.status] : null
                return (
                  <div key={group.project} className="pt-1.5">
                    <button
                      type="button"
                      aria-expanded={!collapsed}
                      onClick={() => toggleDmProject(group.project)}
                      className="w-full min-w-0 flex items-center gap-1.5 rounded-lg px-2 py-1.5 text-[11px] font-semibold text-slate-400 hover:bg-slate-800/50 hover:text-slate-200 transition cursor-pointer"
                    >
                      {collapsed ? (
                        <ChevronRight aria-hidden="true" className="w-3.5 h-3.5 shrink-0 text-slate-500" />
                      ) : (
                        <ChevronDown aria-hidden="true" className="w-3.5 h-3.5 shrink-0 text-slate-500" />
                      )}
                      <span className="truncate tracking-wide">{group.project}</span>
                      <span className="shrink-0 rounded bg-slate-800/80 px-1.5 py-0.5 text-[10px] font-medium text-slate-400 tabular-nums">
                        {group.items.length}
                      </span>
                      {collapsed && (statusMeta || group.unreadCount > 0) && (
                        <span className="ml-auto flex shrink-0 items-center gap-1.5">
                          {statusMeta && (
                            <span
                              role="img"
                              title={statusMeta.label}
                              aria-label={statusMeta.label}
                              className={`size-2 shrink-0 rounded-full ${statusMeta.dotClass}`}
                            />
                          )}
                          {group.unreadCount > 0 && (
                            <span className="shrink-0 whitespace-nowrap rounded-full bg-indigo-500 px-1.5 py-0.5 text-[10px] font-bold text-white tabular-nums">
                              {group.unreadCount}
                            </span>
                          )}
                        </span>
                      )}
                    </button>
                    {!collapsed && (
                      <div className="mt-0.5 space-y-0.5">
                        {group.items.map(({ channel: c, agent: ag }) => (
                          <button
                            key={c.id}
                            type="button"
                            onClick={() => selectChannel(c, true)}
                            className={`w-full flex items-center gap-2.5 rounded-lg px-2.5 py-2 transition cursor-pointer ${
                              section === 'chats' && activeChannelId === c.id
                                ? 'bg-slate-800'
                                : 'hover:bg-slate-800/40'
                            }`}
                          >
                            <ChatAgentAvatar agent={ag} fallbackName={c.name} className="size-8 rounded-lg text-[10px]" />
                            <AgentIdentity agent={ag} fallbackName={c.name} nameClassName="text-[13px] font-semibold text-slate-100" />
                            {c.unread_count > 0 && (
                              <span className="shrink-0 whitespace-nowrap rounded-full bg-indigo-500 px-1.5 py-0.5 text-[10px] font-bold text-white">
                                {c.unread_count}
                              </span>
                            )}
                          </button>
                        ))}
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          </div>

          {/* 3. Topic Forum Channels (Zulip style) */}
          <div>
            <div className="flex items-center justify-between px-2 mb-1">
              <span className="text-[10px] font-semibold uppercase tracking-wider text-slate-500">
                话题频道
              </span>
              <button
                type="button"
                onClick={() => {
                  setNewChannelForm((f) => ({ ...f, kind: 'public' }))
                  setNewChannelOpen(true)
                }}
                className="text-slate-500 hover:text-slate-200 p-0.5 cursor-pointer"
                title="新建话题频道"
              >
                <Plus className="w-3.5 h-3.5" />
              </button>
            </div>
            <div className="space-y-0.5">
              {forumChannels.map((c) => (
                <button
                  key={c.id}
                  type="button"
                  onClick={() => selectChannel(c, false)}
                  className={`w-full flex items-center gap-2 rounded-lg px-2.5 py-1.5 text-xs transition cursor-pointer ${
                    section === 'topics' && activeChannelId === c.id
                      ? 'bg-slate-800 text-white font-medium'
                      : 'text-slate-400 hover:text-slate-200 hover:bg-slate-800/40'
                  }`}
                >
                  {c.kind === 'quiet_sync' ? (
                    <BellOff className="w-3.5 h-3.5 text-slate-500 shrink-0" />
                  ) : (
                    <Hash className="w-3.5 h-3.5 text-slate-500 shrink-0" />
                  )}
                  <span className="truncate">{c.name}</span>
                  {c.unread_count > 0 ? (
                    <UnreadBadge channel={c} count={c.unread_count} className="ml-auto px-1.5 text-[10px]" />
                  ) : (
                    <span className="ml-auto text-[10px] text-slate-600">{c.topic_count}</span>
                  )}
                </button>
              ))}
            </div>
          </div>

          {/* 4. Agent <-> Agent Private Chats (Read-only Observer) */}
          {agentDmChannels.length > 0 && (
            <div>
              <div className="flex items-center gap-1 px-2 mb-1 text-[10px] font-semibold uppercase tracking-wider text-violet-400/80">
                <Eye className="w-3 h-3" />
                <span>员工私聊 · 旁观</span>
              </div>
              <div className="space-y-0.5">
                {agentDmChannels.map((c) => {
                  const peerNames = [c.peer_agent_a, c.peer_agent_b]
                    .map((id) => agents.find((a) => a.id === id))
                    .filter((a): a is NonNullable<typeof a> => !!a)
                  const displayTitle =
                    peerNames.length >= 2
                      ? peerNames.map((a) => agentDisplayName(a.name, a.id)).join(' ↔ ')
                      : formatAgentTitle(c.name, agents)
                  const fullTitle =
                    peerNames.length >= 2 ? peerNames.map((a) => a.name).join(' ↔ ') : c.name
                  return (
                    <button
                      key={c.id}
                      type="button"
                      onClick={() => selectChannel(c, true)}
                      title={fullTitle}
                      className={`w-full flex items-center gap-2 rounded-lg px-2.5 py-1.5 text-xs transition cursor-pointer ${
                        section === 'chats' && activeChannelId === c.id
                          ? 'bg-violet-500/20 text-violet-100 font-medium border border-violet-500/30'
                          : 'text-slate-400 hover:text-slate-200 hover:bg-slate-800/40'
                      }`}
                    >
                      <Eye className="w-3.5 h-3.5 text-violet-400/80 shrink-0" />
                      <span className="truncate">{displayTitle}</span>
                      {c.unread_count > 0 && (
                        <UnreadBadge channel={c} count={c.unread_count} className="ml-auto px-1.5 text-[10px]" />
                      )}
                    </button>
                  )
                })}
              </div>
            </div>
          )}
        </div>

        {/* Compact Live Quota Strip (click -> Ops Quota Monitor) */}
        {quotas && quotas.cards.length > 0 && (
          <button
            type="button"
            onClick={() => setSection('team')}
            className="mx-2.5 mb-2 rounded-xl border border-slate-800/80 bg-[#0b0e14] hover:border-indigo-500/40 px-2.5 py-2 text-left transition cursor-pointer"
            title="每 5 分钟自动刷新，点击查看完整额度监控"
          >
            <div className="flex items-center justify-between text-[10px] text-slate-500 mb-1">
              <span className="font-semibold text-slate-300">实时额度 · 7天</span>
              <span>5m 自动</span>
            </div>
            <div className="grid grid-cols-2 gap-x-2 gap-y-1 text-[10px]">
              {quotas.cards.map((card) => {
                const primary =
                  card.buckets.find(
                    (b) => b.remaining_pct != null && (/weekly/i.test(b.id) || /(?:周|7\s*天)/.test(b.label || ''))
                  ) || card.buckets.find((b) => b.remaining_pct != null)
                const shortName =
                  card.id === 'google-agy-gemini'
                    ? 'Gemini'
                    : card.id === 'google-agy-3p'
                    ? 'Agy-3P'
                    : card.id === 'google-ultra-hermes'
                    ? 'Ultra'
                    : 'GPT'
                const pct = primary?.remaining_pct
                const cls =
                  pct == null
                    ? card.status === 'ok'
                      ? 'text-emerald-300'
                      : 'text-slate-400'
                    : pct <= 15
                    ? 'text-rose-300'
                    : pct <= 40
                    ? 'text-amber-300'
                    : 'text-emerald-300'
                return (
                  <div key={card.id} className="flex items-center justify-between gap-1 truncate">
                    <span className="text-slate-400 truncate">{shortName}</span>
                    <span className={`font-bold tabular-nums ${cls}`}>
                      {pct != null ? `${Math.round(pct)}%` : card.status === 'ok' ? '已绑' : '待绑'}
                    </span>
                  </div>
                )
              })}
            </div>
          </button>
        )}

        {/* Bottom Controls */}
        <div className="border-t border-slate-800/80 p-2.5 flex items-center gap-1.5">
          <button
            type="button"
            onClick={async () => {
              if (!systemState) return
              const res = await api.setGlobalPause(!systemState.global_paused)
              setSystemState((s) => (s ? { ...s, global_paused: res.global_paused } : s))
            }}
            className={`flex-1 inline-flex items-center justify-center gap-1.5 rounded-lg border px-2 py-1.5 text-[11px] font-medium transition cursor-pointer ${
              systemState?.global_paused
                ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-300'
                : 'border-slate-800 bg-slate-900 text-slate-300 hover:border-amber-500/40 hover:text-amber-200'
            }`}
          >
            {systemState?.global_paused ? (
              <>
                <PlayCircle className="w-3.5 h-3.5" />
                恢复运行
              </>
            ) : (
              <>
                <PauseCircle className="w-3.5 h-3.5" />
                全局暂停
              </>
            )}
          </button>
          <button
            type="button"
            onClick={handleLogout}
            className="p-1.5 rounded-lg border border-slate-800 text-slate-400 hover:text-rose-300 hover:border-rose-500/30 cursor-pointer"
            title="退出登录"
          >
            <LogOut className="w-3.5 h-3.5" />
          </button>
        </div>
      </aside>

      {/* Main Content Area */}
      <div className="flex-1 flex min-w-0 min-h-0 overflow-hidden">
        {section === 'inbox' && (
          <div className="flex-1 min-w-0">
            <DecisionInbox
              decisions={decisions}
              agents={agents}
              onUpdated={(u) => setDecisions((prev) => prev.map((x) => (x.id === u.id ? u : x)))}
              onOpenTopic={openChannelTopic}
            />
          </div>
        )}

        {section === 'team' && (
          <div className="flex-1 min-w-0">
            <TeamOpsView
              agents={agents}
              systemState={systemState}
              quotas={quotas}
              onQuotasUpdated={setQuotas}
              onRefreshSystem={() => {
                api.systemState().then(setSystemState).catch(() => {})
                syncAgents()
              }}
              onAgentSaved={(ag, hired) => {
                updateAgent(ag)
                syncAgents()
                if (hired) void refreshChannels(true).catch(() => {})
              }}
              onOpenDm={openAgentDm}
              onOpenTopic={openChannelTopic}
            />
          </div>
        )}

        {/* Compact and foldable layouts share a roster. The desktop sidebar supplies its own. */}
        {section === 'chats' && (
          <div className="flex-1 flex min-w-0 min-h-0">
            <section
              aria-label="聊天列表"
              className={`${detailOnly ? 'hidden' : 'flex'} md:hidden flex-col min-h-0 bg-[#0e121b] ${
                splitPane ? 'w-60 shrink-0 border-r border-slate-800/80' : 'w-full'
              }`}
            >
              <div className="flex items-center justify-between px-4 py-3 border-b border-slate-800/80 bg-[#10141d]">
                <div className="flex items-center gap-2">
                  <img src="/agora-icon.svg" alt="Agora" className="w-6 h-6 rounded-md" />
                  <span className="text-sm font-bold text-white">聊天</span>
                  <span className="text-[10px] text-slate-500">群组 · 私聊 · 旁观</span>
                </div>
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    onClick={() => {
                      setNewChannelForm((f) => ({ ...f, kind: 'group' }))
                      setNewChannelOpen(true)
                    }}
                    className="p-1.5 rounded-lg text-slate-400 hover:text-white cursor-pointer"
                    title="新建群组"
                  >
                    <Plus className="w-4 h-4" />
                  </button>
                  <button
                    type="button"
                    onClick={() => setSearchOpen(true)}
                    className="p-1.5 rounded-lg text-slate-400 hover:text-white cursor-pointer"
                  >
                    <Search className="w-4 h-4" />
                  </button>
                </div>
              </div>

              <div className={`flex-1 overflow-y-auto space-y-4 ${splitPane ? 'p-2' : 'p-3'}`}>
                <div>
                  <div className="text-[10px] font-semibold uppercase tracking-wider text-slate-500 px-1 mb-1.5">
                    群组
                  </div>
                  <div className="space-y-1.5">
                    {groupChannels.map((c) => (
                      <button
                        key={c.id}
                        type="button"
                        onClick={() => selectChannel(c, true)}
                        aria-current={splitPane && activeChannelId === c.id || undefined}
                        className={chatListRowClass(c)}
                      >
                        <div className="w-10 h-10 rounded-xl bg-indigo-500/20 border border-indigo-500/35 flex items-center justify-center text-indigo-300 shrink-0">
                          <Users className="w-5 h-5" />
                        </div>
                        <div className="min-w-0 flex-1">
                          <div className="text-sm font-semibold text-white truncate">{c.name}</div>
                          <div className="text-xs text-slate-400 truncate mt-0.5">{c.description || '群组聊天'}</div>
                        </div>
                        {c.unread_count > 0 && (
                          <span className="shrink-0 whitespace-nowrap rounded-full bg-indigo-500 px-2 py-0.5 text-[11px] font-bold text-white">
                            {c.unread_count}
                          </span>
                        )}
                      </button>
                    ))}
                  </div>
                </div>

                <div>
                  <div className="text-[10px] font-semibold uppercase tracking-wider text-slate-500 px-1 mb-1.5">
                    我的私聊 (1v1)
                  </div>
                  <div className="space-y-1.5">
                    {groupedDms.pinned.map(({ channel: c, agent: ag }) => (
                      <button
                        key={c.id}
                        type="button"
                        onClick={() => selectChannel(c, true)}
                        aria-current={splitPane && activeChannelId === c.id || undefined}
                        className={chatListRowClass(c)}
                      >
                        <ChatAgentAvatar agent={ag} fallbackName={c.name} className="w-10 h-10 rounded-xl text-xs" />
                        <AgentIdentity agent={ag} fallbackName={c.name} />
                        {c.unread_count > 0 && (
                          <span className="shrink-0 whitespace-nowrap rounded-full bg-indigo-500 px-2 py-0.5 text-[11px] font-bold text-white">
                            {c.unread_count}
                          </span>
                        )}
                      </button>
                    ))}
                    {groupedDms.groups.map((group) => {
                      const collapsed = !!collapsedDmProjects[group.project]
                      const statusMeta = group.status ? DM_GROUP_STATUS_META[group.status] : null
                      return (
                        <div key={group.project} className="pt-1.5">
                          <button
                            type="button"
                            aria-expanded={!collapsed}
                            onClick={() => toggleDmProject(group.project)}
                            className="w-full min-w-0 flex items-center gap-2 rounded-xl border border-slate-800/70 bg-[#101520] px-3 py-2 text-xs font-semibold text-slate-300 hover:bg-slate-800/60 hover:text-white transition cursor-pointer"
                          >
                            {collapsed ? (
                              <ChevronRight aria-hidden="true" className="w-3.5 h-3.5 shrink-0 text-slate-500" />
                            ) : (
                              <ChevronDown aria-hidden="true" className="w-3.5 h-3.5 shrink-0 text-slate-500" />
                            )}
                            <span className="truncate">{group.project}</span>
                            <span className="shrink-0 rounded-md bg-slate-800/90 px-1.5 py-0.5 text-[10px] font-medium text-slate-400 tabular-nums">
                              {group.items.length}
                            </span>
                            {collapsed && (statusMeta || group.unreadCount > 0) && (
                              <span className="ml-auto flex shrink-0 items-center gap-2">
                                {statusMeta && (
                                  <span
                                    role="img"
                                    title={statusMeta.label}
                                    aria-label={statusMeta.label}
                                    className={`size-2 shrink-0 rounded-full ${statusMeta.dotClass}`}
                                  />
                                )}
                                {group.unreadCount > 0 && (
                                  <span className="shrink-0 whitespace-nowrap rounded-full bg-indigo-500 px-2 py-0.5 text-[11px] font-bold text-white tabular-nums">
                                    {group.unreadCount}
                                  </span>
                                )}
                              </span>
                            )}
                          </button>
                          {!collapsed && (
                            <div className="mt-1.5 space-y-1.5">
                              {group.items.map(({ channel: c, agent: ag }) => (
                                <button
                                  key={c.id}
                                  type="button"
                                  onClick={() => selectChannel(c, true)}
                                  aria-current={splitPane && activeChannelId === c.id || undefined}
                                  className={chatListRowClass(c)}
                                >
                                  <ChatAgentAvatar agent={ag} fallbackName={c.name} className="w-10 h-10 rounded-xl text-xs" />
                                  <AgentIdentity agent={ag} fallbackName={c.name} />
                                  {c.unread_count > 0 && (
                                    <span className="shrink-0 whitespace-nowrap rounded-full bg-indigo-500 px-2 py-0.5 text-[11px] font-bold text-white">
                                      {c.unread_count}
                                    </span>
                                  )}
                                </button>
                              ))}
                            </div>
                          )}
                        </div>
                      )
                    })}
                  </div>
                </div>

                {agentDmChannels.length > 0 && (
                  <div>
                    <div className="flex items-center gap-1 text-[10px] font-semibold uppercase tracking-wider text-violet-400/90 px-1 mb-1.5">
                      <Eye className="w-3 h-3" />
                      <span>员工间私聊 · 只读旁观</span>
                    </div>
                    <div className="space-y-1.5">
                      {agentDmChannels.map((c) => {
                        const peerNames = [c.peer_agent_a, c.peer_agent_b]
                          .map((id) => agents.find((a) => a.id === id))
                          .filter((a): a is NonNullable<typeof a> => !!a)
                        const displayTitle =
                          peerNames.length >= 2
                            ? peerNames.map((a) => agentDisplayName(a.name, a.id)).join(' ↔ ')
                            : formatAgentTitle(c.name, agents)
                        const fullTitle =
                          peerNames.length >= 2 ? peerNames.map((a) => a.name).join(' ↔ ') : c.name
                        return (
                          <button
                            key={c.id}
                            type="button"
                            onClick={() => selectChannel(c, true)}
                            aria-current={splitPane && activeChannelId === c.id || undefined}
                            title={fullTitle}
                            className={chatListRowClass(c)}
                          >
                            <div className="w-10 h-10 rounded-xl bg-violet-500/20 border border-violet-500/35 flex items-center justify-center text-violet-300 shrink-0">
                              <Eye className="w-5 h-5" />
                            </div>
                            <div className="min-w-0 flex-1">
                              <div className="text-sm font-semibold text-violet-100 truncate">{displayTitle}</div>
                              <div className="text-xs text-slate-400 truncate mt-0.5">实时旁观员工 1v1 协作（不可发言）</div>
                            </div>
                            {c.unread_count > 0 && (
                              <UnreadBadge channel={c} count={c.unread_count} className="px-2 text-[11px]" />
                            )}
                          </button>
                        )
                      })}
                    </div>
                  </div>
                )}
              </div>
            </section>

            {/* Direct Chat Stage */}
            <main className={detailPaneClass}>
              {showingDirectChat && currentTopic ? (
                <TopicStage
                  key={currentTopic.id}
                  topic={currentTopic}
                  channel={activeChannel}
                  messages={messages}
                  unreadDividerId={dividerId}
                  agents={agents}
                  globalPaused={!!systemState?.global_paused}
                  hasMoreMessages={hasMoreMessages}
                  loadingOlder={loadingOlder}
                  totalMessages={totalMessages}
                  onLoadOlder={loadOlderMessages}
                  historyTopics={historyTopics}
                  onSelectTopic={loadSpecificTopic}
                  onBackMobile={backToList}
                  onTopicUpdated={(u) => {
                    setActiveTopicMeta(u)
                    setHistoryTopics((prev) => prev.map((x) => (x.id === u.id ? u : x)))
                  }}
                  onMessageAdded={(m) => {
                    setMessages((prev) => {
                      if (prev.some((x) => x.id === m.id)) return prev
                      setTotalMessages((t) => t + 1)
                      return [...prev, m]
                    })
                  }}
                  onMessageUpdated={(m) => {
                    setMessages((prev) => prev.map((x) => (x.id === m.id ? m : x)))
                  }}
                />
              ) : loadingChat ? (
                <div className="flex-1 flex flex-col items-center justify-center p-8 text-center text-slate-400 gap-2">
                  <RefreshCw className="w-5 h-5 text-indigo-400 animate-spin" />
                  <div className="text-xs">正在打开 {activeChannel?.name || '对话'}…</div>
                </div>
              ) : (
                <div className="flex-1 flex flex-col items-center justify-center p-8 text-center text-slate-500">
                  <img src="/agora-icon.svg" alt="Agora" className="w-12 h-12 opacity-40 mb-3" />
                  <div className="text-sm font-medium text-slate-400">从左侧选择一个群组或私聊开始对话</div>
                </div>
              )}
            </main>
          </div>
        )}

        {/* TOPICS FORUM SECTION (Zulip-style 3-pane Channels x Topics) */}
        {showingForumChannel && (
          <div className="flex-1 flex min-w-0 min-h-0">
            <section
              aria-label="话题列表"
              className={`${detailOnly ? 'hidden' : 'flex'} flex-col min-h-0 shrink-0 border-r border-slate-800/80 bg-[#0e121b] ${
                splitPane ? 'w-64 md:w-72 lg:w-80' : 'w-full'
              }`}
            >
              {/* Mobile Forum Channel Switcher */}
              <div className="md:hidden flex items-center gap-2 px-3.5 py-2.5 border-b border-slate-800/80 bg-[#10141d]">
                <img src="/agora-icon.svg" alt="Agora" className="w-6 h-6 rounded-md" />
                <select
                  value={forumChannels.some((c) => c.id === activeChannelId) ? activeChannelId ?? '' : forumChannels[0]?.id ?? ''}
                  onChange={(e) => setActiveChannelId(Number(e.target.value))}
                  className="min-w-0 flex-1 bg-[#0b0e14] border border-slate-800 rounded-lg px-2.5 py-1.5 text-xs font-medium text-white outline-none"
                >
                  {forumChannels.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.kind === 'quiet_sync' ? `🔕 ${c.name}` : `# ${c.name}`}
                    </option>
                  ))}
                </select>
                <button
                  type="button"
                  onClick={() => setSearchOpen(true)}
                  className="p-1.5 rounded-lg text-slate-400 hover:text-white cursor-pointer"
                >
                  <Search className="w-4 h-4" />
                </button>
              </div>

              {/* Channel Header */}
              <div className="flex items-center justify-between px-4 py-3 border-b border-slate-800/80">
                <div className="min-w-0">
                  <div className="flex items-center gap-1.5 text-sm font-semibold text-white truncate">
                    {activeChannel?.kind === 'quiet_sync' ? (
                      <BellOff className="w-3.5 h-3.5 text-slate-400 shrink-0" />
                    ) : (
                      <Hash className="w-3.5 h-3.5 text-indigo-400 shrink-0" />
                    )}
                    <span className="truncate">{activeChannel?.name || '选择话题频道'}</span>
                    {activeChannel && activeChannel.unread_count > 0 && (
                      <UnreadBadge channel={activeChannel} count={activeChannel.unread_count} className="md:hidden px-1.5 text-[10px]" />
                    )}
                  </div>
                  {activeChannel?.description && (
                    <div className="text-[11px] text-slate-500 truncate mt-0.5">
                      {activeChannel.description}
                    </div>
                  )}
                </div>
                <button
                  type="button"
                  onClick={() => setNewTopicOpen(true)}
                  className="shrink-0 inline-flex items-center gap-1 rounded-lg bg-indigo-500/15 border border-indigo-500/30 hover:bg-indigo-500/25 px-2.5 py-1.5 text-xs font-medium text-indigo-200 transition cursor-pointer"
                >
                  <MessageSquarePlus className="w-3.5 h-3.5" />
                  <span>新话题</span>
                </button>
              </div>

              {/* Topic Filter Bar */}
              <div className="flex items-center gap-1 px-3 py-2 border-b border-slate-800/70 bg-[#0c1018]">
                {(
                  [
                    ['all', `全部 (${topics.length})`],
                    ['unread', `未读 (${topics.filter((t) => (t.unread_count || 0) > 0).length})`],
                    ['open', '进行中'],
                  ] as const
                ).map(([key, label]) => (
                  <button
                    key={key}
                    type="button"
                    onClick={() => setTopicFilter(key)}
                    className={`rounded-lg px-2.5 py-1 text-[11px] font-medium transition cursor-pointer ${
                      topicFilter === key ? 'bg-slate-800 text-white' : 'text-slate-400 hover:text-slate-200'
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>

              {/* Topic List */}
              <div className="flex-1 overflow-y-auto p-2 space-y-1">
                {filteredTopics.length === 0 && (
                  <div className="p-8 text-center text-xs text-slate-500">
                    {topicFilter === 'unread'
                      ? '本频道暂无未读话题'
                      : '本频道暂无话题，点击右上角「新话题」发起讨论'}
                  </div>
                )}
                {filteredTopics.map((t) => {
                  const selected = t.id === activeTopicId
                  const hasActive = agents.some((a) => a.status === 'working' && a.active_topic_id === t.id)
                  let hasDraft = false
                  try {
                    void draftTick
                    hasDraft = !!(localStorage.getItem(`agora_draft_topic_${t.id}`) || '').trim()
                  } catch {
                    // ignore
                  }
                  return (
                    <button
                      key={t.id}
                      type="button"
                      onClick={() => {
                        if (t.id === visibleTopicId && t.unread_count) void markRead(t.channel_id, t.id)
                        loadSpecificTopic(t.id)
                        setMobileShowDetail(true)
                      }}
                      className={`w-full text-left rounded-xl p-3 border transition cursor-pointer ${
                        selected
                          ? 'bg-[#171e2e] border-indigo-500/40'
                          : 'bg-transparent border-transparent hover:bg-slate-800/45'
                      }`}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="text-xs font-semibold text-slate-100 line-clamp-1 flex items-center gap-1.5">
                          {hasActive && (
                            <span className="w-2 h-2 rounded-full bg-emerald-400 animate-pulse shrink-0" />
                          )}
                          {t.status === 'resolved' && (
                            <CheckCircle2 className="w-3.5 h-3.5 text-emerald-400 shrink-0" />
                          )}
                          {hasDraft && (
                            <span className="shrink-0 rounded bg-amber-500/20 border border-amber-500/35 px-1 py-0.5 text-[9px] font-semibold text-amber-300">
                              草稿
                            </span>
                          )}
                          <span className="truncate">{formatAgentTitle(t.title, agents)}</span>
                        </div>
                        <div className="flex items-center gap-1.5 shrink-0">
                          {!!t.unread_count && (
                            <UnreadBadge channel={activeChannel} count={t.unread_count} className="px-1.5 text-[9px]" />
                          )}
                          <span className="text-[10px] text-slate-500">
                            {fmtRelative(t.last_activity_at)}
                          </span>
                        </div>
                      </div>
                      <p className="text-[11px] text-slate-400 line-clamp-2 mt-1 leading-relaxed">
                        {(t.last_message_preview || '暂无内容').replace(/[*`#_~>]+/g, '').trim()}
                      </p>
                      <div className="flex items-center justify-between mt-2 text-[10px] text-slate-500">
                        <span>{t.message_count} 条消息</span>
                        {t.participants.length > 0 && (
                          <span className="truncate max-w-[120px]">
                            {t.participants.map((p) => {
                              const ag = agents.find((a) => a.id === p)
                              return `@${ag ? agentDisplayName(ag.name, ag.id) : agentDisplayName(p)}`
                            }).join(' ')}
                          </span>
                        )}
                      </div>
                    </button>
                  )
                })}
              </div>
            </section>

            {/* Topic Stage */}
            <main className={detailPaneClass}>
              {!direct && currentTopic ? (
                <TopicStage
                  key={currentTopic.id}
                  topic={currentTopic}
                  channel={activeChannel}
                  messages={messages}
                  unreadDividerId={dividerId}
                  agents={agents}
                  globalPaused={!!systemState?.global_paused}
                  hasMoreMessages={hasMoreMessages}
                  loadingOlder={loadingOlder}
                  totalMessages={totalMessages}
                  onLoadOlder={loadOlderMessages}
                  onSelectTopic={loadSpecificTopic}
                  onRollover={project => setRollover({ project, topic: currentTopic })}
                  onBackMobile={backToList}
                  onTopicUpdated={(u) => {
                    setActiveTopicMeta(u)
                    updateTopic(u)
                  }}
                  onMessageAdded={(m) => {
                    setMessages((prev) => {
                      if (prev.some((x) => x.id === m.id)) return prev
                      setTotalMessages((t) => t + 1)
                      return [...prev, m]
                    })
                  }}
                  onMessageUpdated={(m) => {
                    setMessages((prev) => prev.map((x) => (x.id === m.id ? m : x)))
                  }}
                />
              ) : (
                <div className="flex-1 flex flex-col items-center justify-center p-8 text-center text-slate-500">
                  <img src="/agora-icon.svg" alt="Agora" className="w-12 h-12 opacity-40 mb-3" />
                  <div className="text-sm font-medium text-slate-400">选择一个话题开始阅读，或开启新话题</div>
                  <button
                    type="button"
                    onClick={() => setNewTopicOpen(true)}
                    className="mt-4 inline-flex items-center gap-1.5 rounded-xl bg-indigo-500 hover:bg-indigo-400 px-4 py-2 text-xs font-semibold text-white cursor-pointer"
                  >
                    <MessageSquarePlus className="w-4 h-4" />
                    开启第一个话题
                  </button>
                </div>
              )}
            </main>
          </div>
        )}
      </div>

      {/* Foldable layouts keep primary navigation available with the detail pane open. */}
      {!detailOnly && (
        <nav className="md:hidden shrink-0 grid grid-cols-4 border-t border-slate-800/90 bg-[#0f131c] safe-pb">
          <button
            type="button"
            onClick={() => openConversationTab('chats')}
            className={`flex flex-col items-center justify-center py-2 text-[11px] gap-0.5 cursor-pointer ${
              section === 'chats' ? 'text-indigo-300 font-semibold' : 'text-slate-400'
            }`}
          >
            <div className="relative">
              <MessageCircle className="w-5 h-5" />
              {chatsUnreadTotal > 0 && (
                <span className="absolute -top-1 -right-2 rounded-full bg-indigo-500 px-1 text-[9px] font-bold text-white">
                  {chatsUnreadTotal}
                </span>
              )}
            </div>
            <span>聊天</span>
          </button>

          <button
            type="button"
            onClick={() => openConversationTab('topics')}
            className={`flex flex-col items-center justify-center py-2 text-[11px] gap-0.5 cursor-pointer ${
              section === 'topics' ? 'text-indigo-300 font-semibold' : 'text-slate-400'
            }`}
          >
            <div className="relative">
              <Hash className="w-5 h-5" />
              {topicsUnreadTotal > 0 && (
                <span className="absolute -top-1 -right-2 rounded-full bg-indigo-500 px-1 text-[9px] font-bold text-white">
                  {topicsUnreadTotal}
                </span>
              )}
            </div>
            <span>话题</span>
          </button>

          <button
            type="button"
            onClick={() => setSection('inbox')}
            className={`flex flex-col items-center justify-center py-2 text-[11px] gap-0.5 cursor-pointer ${
              section === 'inbox' ? 'text-amber-300 font-semibold' : 'text-slate-400'
            }`}
          >
            <div className="relative">
              <Inbox className="w-5 h-5" />
              {pendingDecisionsCount > 0 && (
                <span className="absolute -top-1 -right-2 rounded-full bg-amber-500 px-1 text-[9px] font-bold text-slate-950">
                  {pendingDecisionsCount}
                </span>
              )}
            </div>
            <span>拍板</span>
          </button>

          <button
            type="button"
            onClick={() => setSection('team')}
            className={`flex flex-col items-center justify-center py-2 text-[11px] gap-0.5 cursor-pointer ${
              section === 'team' ? 'text-sky-300 font-semibold' : 'text-slate-400'
            }`}
          >
            <Server className="w-5 h-5" />
            <span>运维</span>
          </button>
        </nav>
      )}

      {/* Modals */}
      {rollover && (
        <RolloverDialog target={rollover} onCancel={() => setRollover(null)} onConfirm={handleRollover} />
      )}
      <SearchModal
        open={searchOpen}
        onClose={() => setSearchOpen(false)}
        onSelectResult={openChannelTopic}
      />

      {newChannelOpen && (
        <div
          className="fixed inset-0 z-50 bg-black/75 backdrop-blur-sm flex items-center justify-center p-4"
          onClick={() => setNewChannelOpen(false)}
        >
          <div
            className="w-full max-w-md rounded-2xl border border-slate-800 bg-[#12161f] p-5 shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between mb-4">
              <h3 className="text-sm font-semibold text-white">新建群组 / 话题频道</h3>
              <button
                type="button"
                onClick={() => setNewChannelOpen(false)}
                className="p-1 text-slate-400 hover:text-white cursor-pointer"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <form onSubmit={handleCreateChannel} className="space-y-3">
              <div>
                <label className="block text-xs text-slate-400 mb-1">名称 *</label>
                <input
                  required
                  value={newChannelForm.name}
                  onChange={(e) => setNewChannelForm((f) => ({ ...f, name: e.target.value }))}
                  placeholder="例如：产品攻坚群 / 室内设计话题区"
                  className="w-full rounded-xl border border-slate-800 bg-[#0b0e14] px-3 py-2 text-xs text-slate-100 outline-none focus:border-indigo-500"
                />
              </div>
              <div>
                <label className="block text-xs text-slate-400 mb-1">形态</label>
                <select
                  value={newChannelForm.kind}
                  onChange={(e) =>
                    setNewChannelForm((f) => ({
                      ...f,
                      kind: e.target.value as 'group' | 'public' | 'quiet_sync',
                    }))
                  }
                  className="w-full rounded-xl border border-slate-800 bg-[#0b0e14] px-3 py-2 text-xs text-slate-100 outline-none"
                >
                  <option value="group">群组聊天（所有成员在同一会话中讨论）</option>
                  <option value="public">话题频道（按话题归档深度讨论，类似 Zulip）</option>
                  <option value="quiet_sync">静音话题频道（员工 1:1 讨论，不打扰 Master）</option>
                </select>
              </div>
              <div>
                <label className="block text-xs text-slate-400 mb-1">简介</label>
                <input
                  value={newChannelForm.description}
                  onChange={(e) => setNewChannelForm((f) => ({ ...f, description: e.target.value }))}
                  placeholder="负责什么项目或协作场景…"
                  className="w-full rounded-xl border border-slate-800 bg-[#0b0e14] px-3 py-2 text-xs text-slate-100 outline-none"
                />
              </div>
              <div className="flex justify-end pt-2">
                <button
                  type="submit"
                  className="rounded-xl bg-indigo-500 hover:bg-indigo-400 px-4 py-2 text-xs font-semibold text-white cursor-pointer"
                >
                  立即创建
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {newTopicOpen && (
        <NewTopicModal
          channelName={activeChannel?.name}
          agents={agents}
          title={newTopicForm.title}
          content={newTopicForm.content}
          onChange={updateNewTopicForm}
          onSubmit={handleCreateTopic}
          onClose={() => setNewTopicOpen(false)}
        />
      )}
    </div>
  )
}
