import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { runnerImport } from 'vite'

const source = fileURLToPath(new URL('../src/agentIdentity.ts', import.meta.url))
const { module: { agentDisplayName, agentIdentity, agentMentionToken, formatAgentTitle, resolveAgentIdentity } } = await runnerImport(source)

const purple = { nameColorClass: 'text-purple-200 in-[button.bg-slate-800]:text-purple-100', colorClass: 'text-purple-400' }
const gray = { nameColorClass: 'text-slate-100', colorClass: 'text-slate-300' }
const orange = { nameColorClass: 'text-orange-200 in-[button.bg-slate-800]:text-orange-100', colorClass: 'text-orange-400' }
const neutral = { nameColorClass: 'text-slate-100', colorClass: 'text-slate-400' }

for (const [id, name, model, provider, displayName, subtitle, colors] of [
  ['master', 'Agora', 'gemini-4-neon', 'hermes', 'Agora', 'Agora · neon', purple],
  ['gpt-agora', 'GPT_Agora', 'gpt-6.2-astra', 'codex', 'GPT_Agora', 'Agora · astra 6.2', gray],
  ['gemini', 'neon_AIDND_Vesper', 'gemini-4-neon-high', 'agy', 'Vesper', 'AIDND · neon', purple],
  ['gpt', 'sol_AIDND_Cinderrook', '', 'codex', 'Cinderrook', 'AIDND · sol', gray],
  ['opus-aidnd', 'opus_AIDND_Seraphine', 'claude-opus-5-5-high', 'agy', 'Seraphine', 'AIDND · opus 5.5', orange],
]) {
  test(`formats the business card for ${name}`, () => {
    const employee = Object.freeze({ id, name, model, provider })
    assert.deepEqual(agentIdentity(employee), { displayName, subtitle, ...colors })
  })
}

test('uses the configured model when the name prefix or runtime points to a different family', () => {
  for (const [model, expected, colors] of [
    ['claude-sonnet-4-6', 'sonnet', orange],
    ['anthropic/CLAUDE-OPUS-5-5', 'opus 5.5', orange],
    ['gpt-6.3-astra', 'astra 6.3', gray],
    ['gpt-6.2-sol', 'sol 6.2', gray],
    ['gemini-4-hydrogen', 'hydrogen', purple],
    ['gemini-4-carbon-high', 'carbon', purple],
    ['gemini-3.5-flash-lite', 'flash-lite', purple],
  ]) {
    const result = agentIdentity({ id: 'staff', name: 'neon_项目_松柏', provider: 'codex', model })
    assert.deepEqual(result, { displayName: '松柏', subtitle: `项目 · ${expected}`, ...colors })
  }
})

test('keeps complete legacy or malformed names without guessing a project', () => {
  for (const name of ['Legacy', 'Gpt_AIDND', 'sol__Alias', '_AIDND_Alias', 'sol_AIDND_', 'x_y_z_extra', 'old name_p_alias']) {
    assert.deepEqual(agentIdentity({ id: 'legacy', name, model: '', provider: 'hermes' }), {
      displayName: name, subtitle: 'hermes', ...purple,
    })
  }
})

test('renders the DM channel name while the employee profile is loading', () => {
  assert.deepEqual(agentIdentity({ name: 'opus_AIDND_Seraphine' }), {
    displayName: 'Seraphine', subtitle: 'AIDND · opus', ...orange,
  })
})

test('preserves an unfamiliar model and only uses a known provider for its color', () => {
  const employee = { id: 'old', name: 'Old', provider: 'agy', model: 'custom-model-v2' }
  assert.deepEqual(agentIdentity(employee), { displayName: 'Old', subtitle: 'custom-model-v2', ...neutral })
  assert.deepEqual(agentIdentity({ ...employee, provider: 'codex' }), {
    displayName: 'Old', subtitle: 'custom-model-v2', ...gray,
  })
  assert.deepEqual(agentIdentity({ ...employee, model: '  ', provider: '' }), {
    displayName: 'Old', subtitle: '', ...neutral,
  })
})

test('extracts real display names and mention tokens consistently across all formats', () => {
  assert.equal(agentDisplayName('neon_AIDND_Vesper', 'gemini'), 'Vesper')
  assert.equal(agentDisplayName('sol_AIDND_Cinderrook', 'gpt'), 'Cinderrook')
  assert.equal(agentDisplayName('opus_AIDND_Seraphine', 'opus-aidnd'), 'Seraphine')
  assert.equal(agentDisplayName('neon_Agora_Halcyon', 'halcyon'), 'Halcyon')
  assert.equal(agentDisplayName('Agora', 'master'), 'Agora')
  assert.equal(agentDisplayName('GPT_Agora', 'gpt-agora'), 'GPT_Agora')
  assert.equal(agentMentionToken({ id: 'gemini', name: 'neon_AIDND_Vesper' }), 'Vesper')
  assert.equal(agentMentionToken({ id: 'master', name: 'Agora' }), 'Agora')
  assert.equal(agentMentionToken({ id: 'gpt-agora', name: 'GPT_Agora' }), 'GPT_Agora')
})

test('smooths legacy peer DM and topic titles without mangling snake_case code identifiers', () => {
  const roster = [
    { id: 'master', name: 'Agora', provider: 'agy', model: 'gemini-4-neon' },
    { id: 'halcyon', name: 'neon_Agora_Halcyon', provider: 'agy', model: 'gemini-4-neon-high' },
    { id: 'gemini', name: 'neon_AIDND_Vesper', provider: 'agy', model: 'gemini-4-neon-high' },
  ]
  assert.equal(formatAgentTitle('Agora ↔ neon_Agora_Halcyon', roster), 'Agora ↔ Halcyon')
  assert.equal(formatAgentTitle('neon_AIDND_Vesper ↔ sol_AIDND_Cinderrook'), 'Vesper ↔ Cinderrook')
  assert.equal(formatAgentTitle('neon_AIDND_Vesper'), 'Vesper')
  assert.equal(formatAgentTitle('协作裁决 · 话题 #12 · Agora ↔ neon_Agora_Halcyon', roster), '协作裁决 · 话题 #12 · Agora ↔ Halcyon')
  // Code identifiers in arbitrary topic titles must stay intact
  assert.equal(formatAgentTitle('重构 user_auth_token 验证逻辑', roster), '重构 user_auth_token 验证逻辑')

  const resolved = resolveAgentIdentity(roster, { id: 'gemini', name: 'neon_AIDND_Vesper' })
  assert.equal(resolved.displayName, 'Vesper')
  assert.equal(resolved.fullName, 'neon_AIDND_Vesper')
  assert.equal(resolved.subtitle, 'AIDND · neon')
})
