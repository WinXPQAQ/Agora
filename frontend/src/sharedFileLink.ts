export interface ParsedSharedFileLink {
  relPath: string
  encodedRelPath: string
  apiPath: string
  rawPath: string
  hash: string
  href: string
}

const SHARED_PREFIX_RE =
  /^(?:file:\/\/(?:localhost)?(?:\/home\/xp\/ai-corp)?\/company\/shared\/|(?:\/home\/xp\/ai-corp)?\/company\/shared\/|\/api\/shared-files\/)/i

function safeDecodeSegment(segment: string): string {
  try {
    return decodeURIComponent(segment)
  } catch {
    return segment
  }
}

export function parseSharedFileLink(value: string): ParsedSharedFileLink | null {
  if (!value) return null
  const trimmed = value.trim()
  if (!trimmed || /[\x00-\x1f\x7f\\]/.test(trimmed)) return null

  const match = SHARED_PREFIX_RE.exec(trimmed)
  if (!match) return null

  let rest = trimmed.slice(match[0].length)
  let hash = ''
  const hashIndex = rest.indexOf('#')
  if (hashIndex !== -1) {
    hash = rest.slice(hashIndex)
    rest = rest.slice(0, hashIndex)
  }

  const queryIndex = rest.indexOf('?')
  if (queryIndex !== -1) {
    rest = rest.slice(0, queryIndex)
  }

  if (!rest || rest.endsWith('/')) return null

  const rawSegments = rest.split('/')
  const decodedSegments: string[] = []
  for (const rawSeg of rawSegments) {
    if (!rawSeg || rawSeg === '.' || rawSeg === '..') return null
    const decoded = safeDecodeSegment(rawSeg)
    if (
      !decoded ||
      decoded === '.' ||
      decoded === '..' ||
      decoded.includes('/') ||
      decoded.includes('\\') ||
      /[\x00-\x1f\x7f]/.test(decoded)
    ) {
      return null
    }
    decodedSegments.push(decoded)
  }

  if (decodedSegments.length === 0) return null

  const relPath = decodedSegments.join('/')
  const encodedRelPath = decodedSegments.map((seg) => encodeURIComponent(seg)).join('/')
  const apiPath = `/api/shared-files/${encodedRelPath}`
  const rawPath = `${apiPath}?raw=1`
  return {
    relPath,
    encodedRelPath,
    apiPath,
    rawPath,
    hash,
    href: `${apiPath}${hash}`,
  }
}

export function sharedFileLink(value: string): string {
  const parsed = parseSharedFileLink(value)
  return parsed ? parsed.href : value
}

export function sharedFileRawLink(value: string): string | null {
  const parsed = parseSharedFileLink(value)
  return parsed ? parsed.rawPath : null
}
