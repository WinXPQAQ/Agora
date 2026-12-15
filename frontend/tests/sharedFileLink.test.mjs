import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { runnerImport } from 'vite'

const sharedSource = fileURLToPath(new URL('../src/sharedFileLink.ts', import.meta.url))
const previewSource = fileURLToPath(new URL('../src/previewLink.ts', import.meta.url))
const { module: { parseSharedFileLink, sharedFileLink, sharedFileRawLink } } = await runnerImport(sharedSource)
const { module: { previewLink } } = await runnerImport(previewSource)

test('maps all 4 shared path variants to /api/shared-files/<rel_path>', () => {
  const cases = [
    ['file:///company/shared/projects/AIDND/report.md', '/api/shared-files/projects/AIDND/report.md', 'projects/AIDND/report.md'],
    ['file:///home/xp/ai-corp/company/shared/projects/AIDND/shot.png', '/api/shared-files/projects/AIDND/shot.png', 'projects/AIDND/shot.png'],
    ['/company/shared/projects/AIDND/report.md', '/api/shared-files/projects/AIDND/report.md', 'projects/AIDND/report.md'],
    ['/home/xp/ai-corp/company/shared/projects/AIDND/shot.png', '/api/shared-files/projects/AIDND/shot.png', 'projects/AIDND/shot.png'],
  ]
  for (const [input, expectedHref, expectedRel] of cases) {
    assert.equal(sharedFileLink(input), expectedHref)
    const parsed = parseSharedFileLink(input)
    assert.equal(parsed?.relPath, expectedRel)
    assert.equal(parsed?.apiPath, expectedHref)
    assert.equal(sharedFileRawLink(input), `${expectedHref}?raw=1`)
  }
})

test('preserves anchors and supports Chinese and percent-encoded paths', () => {
  const rawChinese = 'file:///company/shared/projects/AIDND/验证与复现.md#结论'
  const encodedChinese = '/company/shared/projects/AIDND/%E9%AA%8C%E8%AF%81%E4%B8%8E%E5%A4%8D%E7%8E%B0.md#%E7%BB%93%E8%AE%BA'

  const parsedRaw = parseSharedFileLink(rawChinese)
  assert.equal(parsedRaw?.relPath, 'projects/AIDND/验证与复现.md')
  assert.equal(parsedRaw?.apiPath, '/api/shared-files/projects/AIDND/%E9%AA%8C%E8%AF%81%E4%B8%8E%E5%A4%8D%E7%8E%B0.md')
  assert.equal(parsedRaw?.hash, '#结论')
  assert.equal(parsedRaw?.href, '/api/shared-files/projects/AIDND/%E9%AA%8C%E8%AF%81%E4%B8%8E%E5%A4%8D%E7%8E%B0.md#结论')

  const parsedEncoded = parseSharedFileLink(encodedChinese)
  assert.equal(parsedEncoded?.relPath, 'projects/AIDND/验证与复现.md')
  assert.equal(parsedEncoded?.apiPath, '/api/shared-files/projects/AIDND/%E9%AA%8C%E8%AF%81%E4%B8%8E%E5%A4%8D%E7%8E%B0.md')
  assert.equal(parsedEncoded?.hash, '#%E7%BB%93%E8%AE%BA')

  // Round-trip already-rewritten href and raw URL
  const roundTrip = parseSharedFileLink(parsedRaw.href)
  assert.equal(roundTrip?.relPath, 'projects/AIDND/验证与复现.md')
  const roundTripRaw = parseSharedFileLink(parsedRaw.rawPath)
  assert.equal(roundTripRaw?.relPath, 'projects/AIDND/验证与复现.md')
})

test('rejects traversal, trailing directories, and malformed paths', () => {
  for (const bad of [
    '/company/shared/../secret.txt',
    'file:///company/shared/projects/%2e%2e/secret.txt',
    '/company/shared/projects/..%2fsecret.txt',
    '/company/shared/projects/',
    '/company/shared/',
    '/company/shared/a\\b.txt',
  ]) {
    assert.equal(parseSharedFileLink(bad), null, bad)
    assert.equal(sharedFileLink(bad), bad, bad)
  }
})

test('does not interfere with external URLs or workstation previewLink()', () => {
  const workstation = 'http://pc-gemini:5173/demo/index.html#top'
  assert.equal(parseSharedFileLink(workstation), null)
  assert.equal(sharedFileLink(workstation), workstation)
  assert.equal(previewLink(workstation), '/api/preview/pc-gemini/5173/demo/index.html#top')

  for (const other of ['https://example.com/company/shared/a.md', '/api/uploads/abc.png', 'file:///etc/passwd']) {
    assert.equal(parseSharedFileLink(other), null)
    assert.equal(sharedFileLink(other), other)
  }
})
