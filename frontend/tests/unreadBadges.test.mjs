import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { runnerImport } from 'vite'

const source = fileURLToPath(new URL('../src/unreadBadges.ts', import.meta.url))
const {
  module: {
    NORMAL_UNREAD_BADGE_CLASS,
    QUIET_UNREAD_BADGE_CLASS,
    QUIET_UNREAD_TOOLTIP,
    countChatsTabUnread,
    countTopicsTabUnread,
    isQuietChannel,
    unreadBadgeProps,
    unreadDividerId,
  },
} = await runnerImport(source)

test('excludes quiet_sync channels from the bottom Topics tab unread total', () => {
  // Only quiet_sync has unread -> Topics tab badge must be 0
  assert.equal(
    countTopicsTabUnread([
      { kind: 'public', unread_count: 0 },
      { kind: 'quiet_sync', unread_count: 7 },
    ]),
    0
  )

  // Mixed public + quiet_sync -> only public channels count
  assert.equal(
    countTopicsTabUnread([
      { kind: 'public', unread_count: 3 },
      { kind: 'quiet_sync', unread_count: 12 },
      { kind: 'public', unread_count: 2 },
      { kind: 'dm', unread_count: 9 },
      { kind: 'group', unread_count: 4 },
    ]),
    5
  )

  // Chats includes groups and Master DMs only.
  assert.equal(
    countChatsTabUnread([
      { kind: 'group', unread_count: 1 },
      { kind: 'dm', unread_count: 2 },
      { kind: 'agent_dm', unread_count: 3 },
      { kind: 'public', unread_count: 8 },
      { kind: 'quiet_sync', unread_count: 5 },
    ]),
    3
  )
})

test('agent DMs share the quiet pill and never light up either navigation tab', () => {
  const peer = { kind: 'agent_dm', unread_count: 42 }
  const quiet = { kind: 'quiet_sync', unread_count: 8 }
  assert.equal(isQuietChannel(peer), true)
  assert.equal(countChatsTabUnread([peer, quiet]), 0)
  assert.equal(countTopicsTabUnread([peer, quiet]), 0)
  assert.deepEqual(unreadBadgeProps(peer), unreadBadgeProps(quiet))
})

test('returns subdued gray pill styling and tooltip for quiet_sync and vibrant indigo for normal channels', () => {
  assert.equal(isQuietChannel({ kind: 'quiet_sync' }), true)
  assert.equal(isQuietChannel({ kind: 'public' }), false)
  assert.equal(isQuietChannel(null), false)

  assert.deepEqual(unreadBadgeProps({ kind: 'quiet_sync' }), {
    quiet: true,
    className: QUIET_UNREAD_BADGE_CLASS,
    title: QUIET_UNREAD_TOOLTIP,
  })
  assert.deepEqual(unreadBadgeProps({ kind: 'public' }), {
    quiet: false,
    className: NORMAL_UNREAD_BADGE_CLASS,
    title: undefined,
  })
})

const entry = { id: 7, unread_count: 2, last_read_at: 20, first_unread_id: 4 }
const row = (id, created_at, extra = {}) => ({
  id, topic_id: 7, created_at, completed_at: null, sender_type: 'agent', status: 'done', ...extra,
})

test('anchors above the first unread by completion time, ignoring own and streaming messages', () => {
  const messages = [
    row(1, 20), row(2, 21, { sender_type: 'boss' }), row(3, 22, { status: 'streaming' }),
    row(4, 18, { completed_at: 23 }), row(5, 24, { sender_type: 'system' }),
  ]
  assert.equal(unreadDividerId(entry, messages), 4)
  assert.equal(unreadDividerId(entry, messages.map(m => m.id === 3 ? row(3, 22, { completed_at: 25 }) : m)), 4)
  assert.equal(unreadDividerId(entry, [row(1, 20), row(4, 21, { sender_type: 'system' })]), 4)
  for (const skipped of [row(4, 20), row(4, 21, { sender_type: 'boss' }), row(4, 21, { status: 'streaming' })]) {
    assert.equal(unreadDividerId(entry, [row(1, 10), skipped]), null)
  }
})

test('never draws at the top, on first visit, on a different topic, or when entering with zero unread', () => {
  const page = [row(4, 21), row(5, 22)]
  const history = [row(1, 10), ...page]
  assert.equal(unreadDividerId(entry, page), null)
  assert.equal(unreadDividerId(entry, [row(1, 10), row(5, 22)]), null)
  assert.equal(unreadDividerId(entry, history), 4)
  assert.equal(unreadDividerId({ ...entry, last_read_at: null }, history), null)
  assert.equal(unreadDividerId({ ...entry, unread_count: 0 }, history), null)
  assert.equal(unreadDividerId({ ...entry, id: 8 }, history), null)
  assert.equal(unreadDividerId(null, history), null)
})
