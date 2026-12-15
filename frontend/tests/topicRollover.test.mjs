import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { runnerImport } from 'vite'

const source = fileURLToPath(new URL('../src/topicRollover.ts', import.meta.url))
const components = fileURLToPath(new URL('../src/components/TopicRollover.tsx', import.meta.url))
const { module: { rolloverProject, rolloverTitle } } = await runnerImport(source)
const { module: { TopicContinuation, RolloverDialog } } = await runnerImport(components)
const channel = { id: 5, kind: 'public', archived: false, project_key: 'AIDND' }
const topic = { id: 14, channel_id: 5, title: '阶段一', status: 'open', continued_to_topic_id: null }

test('only an open project forum topic without a successor offers rollover', () => {
  assert.equal(rolloverProject(channel, topic), 'AIDND')
  assert.equal(rolloverProject(channel, { ...topic, continued_from_topic_id: 3 }), 'AIDND')
  for (const kind of ['quiet_sync', 'dm', 'agent_dm', 'group']) {
    assert.equal(rolloverProject({ ...channel, kind }, topic), null)
  }
  for (const room of [null, { ...channel, project_key: null }, { ...channel, archived: true }, { ...channel, id: 2 }]) {
    assert.equal(rolloverProject(room, topic), null)
  }
  for (const fields of [{ status: 'resolved' }, { status: 'archived' }, { continued_to_topic_id: 15 }]) {
    assert.equal(rolloverProject(channel, { ...topic, ...fields }), null)
  }
})

test('rollover trims titles and matches the server’s Unicode length limit', () => {
  assert.equal(rolloverTitle('  新阶段 '), '新阶段')
  assert.equal(rolloverTitle('🚀'.repeat(300)), '🚀'.repeat(300))
  for (const invalid of ['', ' \t', '新\0阶段', '🚀'.repeat(301)]) assert.equal(rolloverTitle(invalid), null)
})

test('intermediate topics retain both links while unrelated topics have no banner', () => {
  const render = links => renderToStaticMarkup(createElement(TopicContinuation, { topic: { ...topic, ...links } }))
  assert.equal(render({}), '')
  const first = render({ continued_to_topic_id: 15 })
  assert.match(first, /本话题已阶段沉淀并接力至新话题/)
  assert.match(first, /前往 #15/)
  assert.doesNotMatch(first, /承接自/)
  const middle = render({ continued_from_topic_id: 3, continued_to_topic_id: 15 })
  assert.match(middle, /承接自 #3/)
  assert.match(middle, /前往 #15/)
  const last = render({ continued_from_topic_id: 3 })
  assert.match(last, /承接自 #3/)
  assert.doesNotMatch(last, /前往/)
})

test('the confirmation dialog identifies the source and exposes server conflict details', () => {
  const target = { topic, project: channel.project_key, error: '请先完成拍板' }
  const dialog = renderToStaticMarkup(createElement(RolloverDialog, { target }))
  assert.match(dialog, /#14 · 阶段一/)
  assert.match(dialog, /role="alert"[^>]*>请先完成拍板/)
  assert.match(dialog, /type="submit"[^>]*disabled/)
})
