import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { runnerImport } from 'vite'

const source = fileURLToPath(new URL('../src/projectMemory.ts', import.meta.url))
const { module: { memoryTabs, projectBudget } } = await runnerImport(source)

test('keeps legacy files and gives each project its own primary-first draft key', () => {
  const files = [{ name: 'SOUL.md', content: 'role' }]
  assert.deepEqual(memoryTabs(files), files)
  const projects = [{ project_key: 'Z', content: 'main' }, { project_key: 'A', content: 'other' }]
  const tabs = memoryTabs(files, projects)
  assert.deepEqual(tabs.map(t => t.name), ['project:Z', 'project:A', 'SOUL.md'])
  assert.deepEqual(tabs.map(t => t.content), ['main', 'other', 'role'])
})

test('counts Unicode code points and permits exact soft and hard boundaries', () => {
  const check = n => projectBudget('🚀'.repeat(n), { soft_limit: 4000, hard_limit: 6000 })
  assert.deepEqual(check(4000), { count: 4000, overSoft: false, overHard: false })
  assert.deepEqual(check(4001), { count: 4001, overSoft: true, overHard: false })
  assert.deepEqual(check(6000), { count: 6000, overSoft: true, overHard: false })
  assert.deepEqual(check(6001), { count: 6001, overSoft: true, overHard: true })
})
