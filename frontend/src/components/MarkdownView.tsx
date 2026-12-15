import { useMemo, type MouseEvent } from 'react'
import { marked } from 'marked'
import createDOMPurify from 'dompurify'
import { previewLink } from '../previewLink'
import { parseSharedFileLink, sharedFileLink, sharedFileRawLink } from '../sharedFileLink'
import { transport } from '../transport'
import { useOptionalSharedFilePreview } from './sharedFilePreviewContext'

marked.setOptions({
  breaks: true,
  gfm: true,
})

const sanitizer = createDOMPurify()
sanitizer.addHook('uponSanitizeAttribute', (element, attribute) => {
  if (element.localName === 'a' && attribute.attrName === 'href') {
    const rewritten = sharedFileLink(attribute.attrValue)
    attribute.attrValue = rewritten !== attribute.attrValue ? rewritten : previewLink(attribute.attrValue)
  } else if (element.localName === 'img' && attribute.attrName === 'src') {
    const rawShared = sharedFileRawLink(attribute.attrValue)
    attribute.attrValue = rawShared ? transport.resolveMediaUrl(rawShared) : previewLink(attribute.attrValue)
  }
})

export function MarkdownView({ content, className = '' }: { content: string; className?: string }) {
  const sharedPreview = useOptionalSharedFilePreview()
  const html = useMemo(() => {
    const raw = marked.parse(content || '') as string
    return sanitizer.sanitize(raw)
  }, [content])

  const handleClick = (event: MouseEvent<HTMLDivElement>) => {
    if (!sharedPreview) return
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
      return
    }
    const target = event.target as HTMLElement | null
    const anchor = target?.closest('a[href]') as HTMLAnchorElement | null
    if (anchor) {
      const href = anchor.getAttribute('href') || ''
      const parsed = parseSharedFileLink(href)
      if (parsed) {
        event.preventDefault()
        event.stopPropagation()
        sharedPreview.openSharedFilePreview(parsed.relPath, anchor)
      }
      return
    }
    const image = target?.closest('img[src]') as HTMLImageElement | null
    if (image) {
      const src = image.getAttribute('src') || ''
      const parsed = parseSharedFileLink(src)
      if (parsed) {
        event.preventDefault()
        event.stopPropagation()
        sharedPreview.openSharedFilePreview(parsed.relPath, image)
      }
    }
  }

  return (
    <div
      className={`agora-prose ${className}`}
      onClick={handleClick}
      dangerouslySetInnerHTML={{ __html: html }}
    />
  )
}
