import { useCallback, useRef, useState, type RefObject } from 'react'
import { api } from './api'
import { RequestWindow } from './requestWindow'
import type { Channel, Message, Topic } from './types'

function readKey(channelId: number, topicId: number | null) {
  return topicId === null ? `channel:${channelId}` : `topic:${topicId}`
}

export function useReadState(visible: RefObject<{ channelId: number | null; topicId: number | null }>) {
  const [channels, setChannels] = useState<Channel[]>([])
  const [topicLists, setTopicLists] = useState(new Map<number, Topic[]>())
  const lists = useRef(topicLists)
  const channelsRequest = useRef(new RequestWindow<'channels', Channel[]>())
  const newChannelsDuringLoad = useRef<Map<number, Channel> | null>(null)
  const topicsRequest = useRef(new RequestWindow<number, void>())
  const reads = useRef(new RequestWindow<string, void>())
  const queuedReads = useRef(new Map<string, { through?: number; latest?: number }>())
  const readVersion = useRef(new Map<number, number>())
  const pending = useRef(new Map<number, {
    count: number
    reconcile: boolean
  }>())
  const topicChanges = useRef(new Map<number, Map<number, Topic>>())

  const storeTopics = useCallback((channelId: number, topics: Topic[]) => {
    lists.current = new Map(lists.current).set(channelId, topics)
    setTopicLists(lists.current)
  }, [])

  const addChannel = useCallback((channel: Channel) => {
    newChannelsDuringLoad.current?.set(channel.id, channel)
    setChannels((prev) => prev.some((ch) => ch.id === channel.id) ? prev : [...prev, channel])
  }, [])

  const refreshChannels = useCallback(function refresh(changed = false): Promise<Channel[]> {
    const requests = channelsRequest.current
    if (changed) requests.invalidate('channels')
    return requests.run('channels', async () => {
      const versions = new Map(readVersion.current)
      const additions = new Map<number, Channel>()
      newChannelsDuringLoad.current = additions
      let result: Channel[]
      try {
        result = await api.listChannels()
      } finally {
        newChannelsDuringLoad.current = null
      }
      for (const channel of additions.values()) {
        if (!result.some((ch) => ch.id === channel.id)) result.push(channel)
      }
      const protectedIds = new Set<number>()
      let stale = false
      for (const ch of result) {
        const batch = pending.current.get(ch.id)
        if (batch) {
          batch.reconcile = true
          protectedIds.add(ch.id)
        } else if (versions.get(ch.id) !== readVersion.current.get(ch.id)) {
          protectedIds.add(ch.id)
          stale = true
        }
      }
      setChannels((prev) => result.map((ch) => protectedIds.has(ch.id)
        ? { ...ch, unread_count: prev.find((c) => c.id === ch.id)?.unread_count ?? ch.unread_count }
        : ch))
      // Queue a later snapshot; awaiting it here would wait on our own request.
      if (stale) void refresh(true).catch(() => {})
      return result
    })
  }, [])

  const refreshTopics = useCallback(function refresh(channelId: number, changed = false): Promise<void> {
    const requests = topicsRequest.current
    if (changed) requests.invalidate(channelId)
    return requests.run(channelId, async () => {
      const version = readVersion.current.get(channelId)
      const updates = new Map<number, Topic>()
      topicChanges.current.set(channelId, updates)
      try {
        const result = await api.listTopics(channelId)
        if (version !== readVersion.current.get(channelId)) {
          void refresh(channelId, true).catch(() => {})
          return
        }
        const batch = pending.current.get(channelId)
        if (batch) batch.reconcile = true
        const merged = new Map(result.map((topic) => [topic.id, topic]))
        for (const [id, topic] of updates) merged.set(id, topic)
        const topics = [...merged.values()].map((t) =>
          batch && (reads.current.covers(readKey(channelId, null)) || reads.current.covers(readKey(channelId, t.id)))
            ? { ...t, unread_count: 0 } : t)
        storeTopics(channelId, topics.sort((a, b) => b.last_activity_at - a.last_activity_at || b.id - a.id))
      } finally {
        topicChanges.current.delete(channelId)
      }
    })
  }, [storeTopics])

  const updateTopic = useCallback((topic: Topic) => {
    // A topic.updated snapshot generated with the message may follow its local read.
    const covered = reads.current.covers(readKey(topic.channel_id, topic.id)) ||
      reads.current.covers(readKey(topic.channel_id, null))
    const next = covered ? { ...topic, unread_count: 0 } : topic
    topicChanges.current.get(topic.channel_id)?.set(topic.id, next)
    const prev = lists.current.get(topic.channel_id)
    if (prev) storeTopics(topic.channel_id, [next, ...prev.filter((t) => t.id !== topic.id)]
      .sort((a, b) => b.last_activity_at - a.last_activity_at || b.id - a.id))
  }, [storeTopics])

  const messageArrived = useCallback((message: Message, channelId: number | undefined, channels: Channel[]) => {
    // The WS message itself names only the topic. Unknown history topics may belong
    // to any recently acknowledged channel; invalidate those writes without sending one.
    const topicKey = `topic:${message.topic_id}`
    reads.current.invalidate(topicKey)
    const queued = queuedReads.current.get(topicKey)
    if (queued) queued.latest = message.id
    const owner = channelId ?? channels.find((ch) => ch.default_topic_id === message.topic_id ||
      lists.current.get(ch.id)?.some((t) => t.id === message.topic_id))?.id
    const invalidateChannel = (id: number) => {
      reads.current.invalidate(readKey(id, null))
      const batch = pending.current.get(id)
      if (batch) batch.reconcile = true
    }
    if (owner !== undefined) invalidateChannel(owner)
    else for (const ch of channels) invalidateChannel(ch.id)
  }, [])

  const receiveRead = useCallback((channelId: number, topicId: number | null, forum: boolean) => {
    if (reads.current.covers(readKey(channelId, topicId))) return
    void refreshChannels(true).catch(() => {})
    if (forum) void refreshTopics(channelId, true).catch(() => {})
  }, [refreshChannels, refreshTopics])

  const markRead = useCallback((channelId: number, topicId: number | null, messageId?: number) => {
    if (messageId === undefined && topicId !== null && reads.current.covers(readKey(channelId, null))) return
    const key = readKey(channelId, topicId)
    const target = queuedReads.current.get(key) ?? { latest: messageId }
    // Reopening a topic also shows messages received while this write was queued.
    target.through = messageId ?? target.latest
    const batch = pending.current.get(channelId) ?? { count: 0, reconcile: false }
    const advanceVersion = () => readVersion.current.set(channelId, (readVersion.current.get(channelId) ?? 0) + 1)
    void reads.current.run(key, async () => {
      try {
        const through = target.through
        queuedReads.current.delete(key)
        // An unbounded navigation read is only valid while that pane is on screen.
        // A queued live read can still acknowledge its last visible message after exit.
        if (through === undefined && (document.hidden || visible.current.channelId !== channelId ||
          (topicId !== null && visible.current.topicId !== topicId))) {
          reads.current.invalidate(key)
          batch.reconcile = true
          return
        }
        const channel = topicId === null
          ? await api.markChannelRead(channelId)
          : (await api.markTopicRead(topicId, through)).channel
        if (channel?.id !== channelId) batch.reconcile = true
        else if (!batch.reconcile) setChannels((prev) => prev.map((ch) => ch.id === channelId ? channel : ch))
      } catch (err) {
        batch.reconcile = true
        throw err
      } finally {
        if (--batch.count === 0) {
          pending.current.delete(channelId)
          advanceVersion()
          if (batch.reconcile) {
            void refreshChannels(true).catch(() => {})
            if (lists.current.has(channelId)) void refreshTopics(channelId, true).catch(() => {})
          }
        }
      }
    }, () => {
      queuedReads.current.set(key, target)
      if (batch.count) batch.reconcile = true
      batch.count++
      pending.current.set(channelId, batch)
      advanceVersion()
      const list = lists.current.get(channelId)
      const unread = list?.find((t) => t.id === topicId)?.unread_count ?? 0
      if (list) storeTopics(channelId, list.map((t) =>
        (topicId === null || t.id === topicId) && t.unread_count ? { ...t, unread_count: 0 } : t
      ))
      setChannels((prev) => prev.map((ch) => ch.id === channelId
        ? { ...ch, unread_count: topicId === null ? 0 : Math.max(0, ch.unread_count - unread) }
        : ch))
    }).catch(() => {})
  }, [refreshChannels, refreshTopics, storeTopics, visible])

  return { channels, addChannel, topicLists, refreshChannels, refreshTopics, updateTopic, messageArrived, receiveRead, markRead }
}
