import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { runnerImport } from 'vite'

const source = fileURLToPath(new URL('../src/mentionTrigger.ts', import.meta.url))
const {
  module: { applyMentionSelection, filterMentionAgents, findActiveMention },
} = await runnerImport(source)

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
    current_task: '',
    started_at: null,
    active_topic_id: null,
    session_id: '',
    enabled: true,
    is_sandbox: false,
    ...extra,
  }
}

test('triggers on start-of-line, whitespace, newline, Chinese characters, punctuation, and full-width ＠', () => {
  assert.deepEqual(findActiveMention('@', 1), { start: 0, end: 1, query: '' })
  assert.deepEqual(findActiveMention('@ve', 3), { start: 0, end: 3, query: 've' })
  assert.deepEqual(findActiveMention('hello @ha', 9), { start: 6, end: 9, query: 'ha' })
  assert.deepEqual(findActiveMention('第一行\n@Hal', 8), { start: 4, end: 8, query: 'Hal' })

  // Chinese without space before @
  assert.deepEqual(findActiveMention('请帮我找@', 5), { start: 4, end: 5, query: '' })
  assert.deepEqual(findActiveMention('帮我问@ve', 6), { start: 3, end: 6, query: 've' })

  // Full-width Chinese IME ＠
  assert.deepEqual(findActiveMention('用＠', 2), { start: 1, end: 2, query: '' })
  assert.deepEqual(findActiveMention('用＠ser', 5), { start: 1, end: 5, query: 'ser' })

  // Chinese and ASCII punctuation before @
  assert.deepEqual(findActiveMention('好的，@', 4), { start: 3, end: 4, query: '' })
  assert.deepEqual(findActiveMention('hi,@ve', 6), { start: 3, end: 6, query: 've' })
  assert.deepEqual(findActiveMention('注意:@', 4), { start: 3, end: 4, query: '' })
  assert.deepEqual(findActiveMention('(@Hal', 5), { start: 1, end: 5, query: 'Hal' })
})

test('does not misfire on emails, ASCII words, double @@, or text after punctuation', () => {
  for (const [text, cursor] of [
    ['test@example.com', 16],
    ['test@example.com', 5],
    ['test@', 5],
    ['foo.bar@baz', 11],
    ['user_1@host', 11],
    ['a+b@c', 5],
    ['foo-bar@x', 9],
    ['@@', 2],
    ['请帮我找@Vesper，麻烦看看', 16],
    ['请帮我找@Vesper 然后看看', 16],
    ['普通文本', 4],
    ['', 0],
  ]) {
    assert.equal(findActiveMention(text, cursor), null, `${text} @${cursor}`)
  }
})

test('replaces active mention accurately at mid-sentence cursor without breaking trailing text', () => {
  // End of Chinese sentence (no space before @)
  const endMention = findActiveMention('请帮我找@ve', 7)
  assert.deepEqual(applyMentionSelection('请帮我找@ve', endMention, 'Vesper'), {
    text: '请帮我找@Vesper ',
    cursor: 12,
  })

  // Full-width ＠ replaced with half-width @
  const fwMention = findActiveMention('用＠ha', 4)
  assert.deepEqual(applyMentionSelection('用＠ha', fwMention, 'Halcyon'), {
    text: '用@Halcyon ',
    cursor: 10,
  })

  // Mid-sentence insertion preserves suffix
  const midText = '请帮我找@ve看下这个bug'
  const midMention = findActiveMention(midText, 7)
  assert.deepEqual(midMention, { start: 4, end: 7, query: 've' })
  assert.deepEqual(applyMentionSelection(midText, midMention, 'Vesper'), {
    text: '请帮我找@Vesper 看下这个bug',
    cursor: 12,
  })

  // Avoids duplicate space when suffix already starts with space
  const midSpaceText = '请帮我找@ve 看看'
  const midSpaceMention = findActiveMention(midSpaceText, 7)
  assert.deepEqual(applyMentionSelection(midSpaceText, midSpaceMention, 'Vesper'), {
    text: '请帮我找@Vesper 看看',
    cursor: 12,
  })

  // Quick-@ button insertion when no active mention
  assert.deepEqual(applyMentionSelection('', null, 'Vesper', 0), {
    text: '@Vesper ',
    cursor: 8,
  })
  assert.deepEqual(applyMentionSelection('请看', null, 'Vesper', 2), {
    text: '请看 @Vesper ',
    cursor: 11,
  })
})

test('filters enabled agents by displayName, project, model, full name, id, and role with prefix priority', () => {
  const roster = [
    mkAgent('master', 'Agora', { role_title: '总管' }),
    mkAgent('gpt-agora', 'GPT_Agora', { provider: 'codex', model: 'gpt-6.2-astra', role_title: '首席工程' }),
    mkAgent('halcyon', 'neon_Agora_Halcyon', { role_title: '全栈研发' }),
    mkAgent('gemini', 'neon_AIDND_Vesper', { role_title: '产品与前端' }),
    mkAgent('gpt', 'sol_AIDND_Cinderrook', { provider: 'codex', model: 'gpt-6.2-sol', role_title: '规则引擎' }),
    mkAgent('opus-aidnd', 'opus_AIDND_Seraphine', { model: 'claude-opus-5-5', role_title: 'QA审查' }),
    mkAgent('meridian', 'neon_AIDND_Meridian', { role_title: '架构师' }),
    mkAgent('disabled', 'neon_AIDND_Ghost', { enabled: false }),
  ]

  assert.equal(filterMentionAgents(roster, '').length, 7)
  assert.deepEqual(
    filterMentionAgents(roster, 've').map((a) => a.id),
    ['gemini']
  )
  assert.deepEqual(
    filterMentionAgents(roster, 'opus').map((a) => a.id),
    ['opus-aidnd']
  )
  assert.deepEqual(
    filterMentionAgents(roster, 'AIDND').map((a) => a.id),
    ['gemini', 'gpt', 'opus-aidnd', 'meridian']
  )
  assert.deepEqual(
    filterMentionAgents(roster, '规则').map((a) => a.id),
    ['gpt']
  )
  assert.deepEqual(filterMentionAgents(roster, 'Ghost'), [])
})
