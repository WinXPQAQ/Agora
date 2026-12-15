import policy from '../../backend/preview_policy.json'

export function previewLink(value: string): string {
  const authority = /^http:\/\/([a-z0-9-]+):[0-9]+(?=[/?#]|$)/i.exec(value)
  if (!authority || !policy.workstations.includes(authority[1].toLowerCase()) || /[\\\x00-\x20\x7f]/.test(value)) {
    return value
  }
  let url: URL
  try {
    // The browser resolves dot segments at the workstation root, before we add the proxy prefix.
    url = new URL(value)
  } catch {
    return value
  }
  const port = Number(url.port)
  if (port < policy.min_port || port > policy.max_port) return value
  return `/api/preview/${url.hostname}/${port}${url.href.slice(url.origin.length)}`
}
