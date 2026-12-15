import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { runnerImport } from 'vite'

const dmGroupsSource = fileURLToPath(new URL('../src/dmGroups.ts', import.meta.url))
const {
  module: {
    DM_PROJECT_COLLAPSED_STORAGE_KEY,
    FALLBACK_DM_GROUP,
    groupDmChannelsByProject,
    loadCollapsedDmProjects,
    saveCollapsedDmProjects,
  },
} = await runnerImport(dmGroupsSource)

function mkAgent(id, name, extra = {}) {
  return {
    id,
    name,
    role_title: 'Engineer',
    avatar_color: '#6366f1',
    provider: 'agy',
    model: 'gemini-4-neon',
    runtime_mode: 'host',
    container_name: '',
    cwd: '',
    persona: '',
    status: 'idle',
    presence: 'idle',
    current_task: '',
    started_at: null,
    active_topic_id: null,
    session_id: '',
    enabled: true,
    is_sandbox: false,
    ...extra,
  }
}

function mkDm(id, agentId, name, unreadCount = 0) {
  return {
    id,
    slug: `dm-${agentId}`,
    name,
    description: `与 ${name} 的私聊`,
    kind: 'dm',
    dm_agent_id: agentId,
    archived: false,
    topic_count: 1,
    unread_count: unreadCount,
  }
}

test('keeps Agora core members uncollapsible at top and groups other projects', () => {
  const agents = [
    mkAgent('master', 'Agora'),
    mkAgent('gpt-agora', 'GPT_Agora', { provider: 'codex', model: 'gpt-6.2-astra' }),
    mkAgent('halcyon', 'neon_Agora_Halcyon'),
    mkAgent('gemini', 'neon_AIDND_Vesper'),
    mkAgent('gpt', 'sol_AIDND_Cinderrook', { provider: 'codex', model: 'gpt-6.2-sol' }),
    mkAgent('opus-aidnd', 'opus_AIDND_Seraphine', { model: 'claude-opus-5-5' }),
    mkAgent('meridian', 'neon_AIDND_Meridian'),
    mkAgent('nova', 'opus_Nebula_Nova', { model: 'claude-opus-5-5' }),
  ]
  const dms = [
    mkDm(1, 'master', 'Agora', 0),
    mkDm(2, 'gemini', 'Vesper', 2),
    mkDm(3, 'gpt-agora', 'GPT_Agora', 1),
    mkDm(4, 'gpt', 'Cinderrook', 0),
    mkDm(5, 'halcyon', 'Halcyon', 0),
    mkDm(6, 'opus-aidnd', 'Seraphine', 3),
    mkDm(7, 'meridian', 'Meridian', 1),
    mkDm(8, 'nova', 'Nova', 4),
  ]

  const grouped = groupDmChannelsByProject(dms, agents)
  assert.deepEqual(
    grouped.pinned.map((x) => x.agent?.id),
    ['master', 'gpt-agora', 'halcyon']
  )
  assert.deepEqual(
    grouped.groups.map((g) => [g.project, g.items.map((x) => x.agent?.id), g.unreadCount]),
    [
      ['AIDND', ['gemini', 'gpt', 'opus-aidnd', 'meridian'], 6],
      ['Nebula', ['nova'], 4],
    ]
  )
})

test('computes collapsed group status with priority error > working > pending_decision > waiting', () => {
  const mkScenario = (agentStates, decisions = []) => {
    const agents = agentStates.map(([id, name, extra]) => mkAgent(id, name, extra))
    const dms = agents.map((a, idx) => mkDm(idx + 1, a.id, a.name, idx))
    return groupDmChannelsByProject(dms, agents, decisions).groups[0]
  }

  // Idle -> null
  assert.equal(
    mkScenario([
      ['a', 'neon_AIDND_Vesper', { status: 'idle', presence: 'idle' }],
      ['b', 'sol_AIDND_Cinderrook', { status: 'idle', presence: 'idle' }],
    ]).status,
    null
  )

  // Waiting only -> waiting
  assert.equal(
    mkScenario([
      ['a', 'neon_AIDND_Vesper', { status: 'idle', presence: 'waiting' }],
      ['b', 'sol_AIDND_Cinderrook', { status: 'idle', presence: 'idle' }],
    ]).status,
    'waiting'
  )

  // Pending decision beats waiting; approved decision does not count
  assert.equal(
    mkScenario(
      [
        ['a', 'neon_AIDND_Vesper', { status: 'idle', presence: 'waiting' }],
        ['b', 'sol_AIDND_Cinderrook', { status: 'idle', presence: 'idle' }],
      ],
      [{ agent_id: 'b', status: 'approved' }]
    ).status,
    'waiting'
  )
  assert.equal(
    mkScenario(
      [
        ['a', 'neon_AIDND_Vesper', { status: 'idle', presence: 'waiting' }],
        ['b', 'sol_AIDND_Cinderrook', { status: 'idle', presence: 'idle' }],
      ],
      [{ agent_id: 'b', status: 'pending' }]
    ).status,
    'pending_decision'
  )

  // Working beats pending decision
  assert.equal(
    mkScenario(
      [
        ['a', 'neon_AIDND_Vesper', { status: 'working', presence: 'working' }],
        ['b', 'sol_AIDND_Cinderrook', { status: 'idle', presence: 'idle' }],
      ],
      [{ agent_id: 'b', status: 'pending' }]
    ).status,
    'working'
  )

  // Error beats working and pending decision
  assert.equal(
    mkScenario(
      [
        ['a', 'neon_AIDND_Vesper', { status: 'working', presence: 'working' }],
        ['b', 'sol_AIDND_Cinderrook', { status: 'error', presence: 'error' }],
      ],
      [{ agent_id: 'a', status: 'pending' }]
    ).status,
    'error'
  )
})

test('places legacy agents without a project segment in the fallback group', () => {
  const agents = [mkAgent('master', 'Agora'), mkAgent('legacy', 'LegacyBot')]
  const dms = [mkDm(1, 'master', 'Agora'), mkDm(2, 'legacy', 'LegacyBot', 2)]
  const grouped = groupDmChannelsByProject(dms, agents)
  assert.equal(grouped.pinned.length, 1)
  assert.equal(grouped.groups.length, 1)
  assert.equal(grouped.groups[0].project, FALLBACK_DM_GROUP)
  assert.equal(grouped.groups[0].unreadCount, 2)
})

test('persists collapsed state safely and never allows Agora core to be collapsed', () => {
  const store = new Map()
  const mockStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
  }

  saveCollapsedDmProjects({ AIDND: true, Agora: true, Nebula: false }, mockStorage)
  assert.equal(store.get(DM_PROJECT_COLLAPSED_STORAGE_KEY), '{"AIDND":true}')
  assert.deepEqual(loadCollapsedDmProjects(mockStorage), { AIDND: true })

  // Corrupt or tampered storage entries are safely handled
  mockStorage.setItem(DM_PROJECT_COLLAPSED_STORAGE_KEY, '{"Agora":true,"AIDND":true,"bad":123}')
  assert.deepEqual(loadCollapsedDmProjects(mockStorage), { AIDND: true })

  mockStorage.setItem(DM_PROJECT_COLLAPSED_STORAGE_KEY, '{not-json')
  assert.deepEqual(loadCollapsedDmProjects(mockStorage), {})
})
