import { Fragment, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { ArrowDown, ArrowUp, Loader2 } from 'lucide-react'
import type { Message } from '../types'

interface Props {
  messages: Message[]
  unreadDividerId: number | null
  totalMessages: number
  hasMoreMessages: boolean
  loadingOlder: boolean
  onLoadOlder?: () => Promise<void> | void
  empty: ReactNode
  children: (message: Message) => ReactNode
}

function nearBottom(viewport: HTMLElement) {
  return viewport.scrollHeight - viewport.scrollTop - viewport.clientHeight <= 8
}

export function MessageStream({
  messages, unreadDividerId, totalMessages, hasMoreMessages, loadingOlder, onLoadOlder, empty, children,
}: Props) {
  const viewportRef = useRef<HTMLDivElement>(null)
  const contentRef = useRef<HTMLDivElement>(null)
  const rowsRef = useRef<HTMLDivElement>(null)
  const following = useRef(true)
  const lastScrollTop = useRef(0)
  const historyAnchor = useRef<{ row: Element; top: number; id: number } | null>(null)
  const [showJump, setShowJump] = useState(false)
  const firstId = messages[0]?.id
  const last = messages.at(-1)
  const previousLastId = useRef(last?.id)

  function updateLayout() {
    const viewport = viewportRef.current!
    // Mobile keeps the detail mounted behind the chat list. Reopen it at the latest message.
    if (!viewport.clientHeight) {
      following.current = true
      setShowJump(false)
      return
    }
    if (following.current) viewport.scrollTop = viewport.scrollHeight
    lastScrollTop.current = viewport.scrollTop
    const atBottom = nearBottom(viewport)
    if (atBottom) following.current = true
    setShowJump(!atBottom)
  }

  useLayoutEffect(() => {
    updateLayout()
    const observer = new ResizeObserver(updateLayout)
    observer.observe(viewportRef.current!)
    observer.observe(contentRef.current!)
    return () => observer.disconnect()
  }, [])

  useLayoutEffect(() => {
    const viewport = viewportRef.current!
    const anchor = historyAnchor.current
    if (anchor && firstId !== anchor.id) {
      historyAnchor.current = null
      if (firstId != null && firstId < anchor.id && viewport.contains(anchor.row)) {
        const top = anchor.row.getBoundingClientRect().top - viewport.getBoundingClientRect().top
        viewport.scrollTop += top - anchor.top
      }
    }
    if (last?.sender_type === 'boss' && last.id !== previousLastId.current) following.current = true
    previousLastId.current = last?.id
    updateLayout()
  }, [firstId, last?.id])

  function loadOlder() {
    if (!onLoadOlder || !hasMoreMessages || loadingOlder || firstId == null) return
    const row = rowsRef.current?.firstElementChild
    if (row) {
      const top = row.getBoundingClientRect().top - viewportRef.current!.getBoundingClientRect().top
      historyAnchor.current = { row, top, id: firstId }
    }
    following.current = false
    onLoadOlder()
  }

  function handleScroll() {
    const viewport = viewportRef.current!
    if (!viewport.clientHeight) return
    const atBottom = nearBottom(viewport)
    const movingUp = viewport.scrollTop < lastScrollTop.current
    lastScrollTop.current = viewport.scrollTop
    if (atBottom) following.current = true
    else if (movingUp) following.current = false
    setShowJump(!atBottom)
    // The reader may scroll again while a history request is in flight.
    const anchor = historyAnchor.current
    if (anchor) anchor.top = anchor.row.getBoundingClientRect().top - viewport.getBoundingClientRect().top
    if (movingUp && !atBottom && viewport.scrollTop < 100) loadOlder()
  }

  function jumpToBottom() {
    const viewport = viewportRef.current!
    following.current = true
    historyAnchor.current = null
    viewport.scrollTo({
      top: viewport.scrollHeight,
      behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth',
    })
  }

  return (
    <div className="relative min-h-0 flex-1">
      <div ref={viewportRef} onScroll={handleScroll} className="h-full overflow-y-auto overflow-x-hidden">
        <div ref={contentRef} className="min-w-0 space-y-4 px-3 sm:px-6 py-4">
          {messages.length > 0 && (
            <div className="flex justify-center pb-1">
              {loadingOlder ? (
                <span className="inline-flex items-center gap-1.5 rounded-full border border-slate-800 bg-slate-900/90 px-3 py-1 text-[11px] text-slate-300">
                  <Loader2 className="w-3 h-3 animate-spin text-indigo-400" />
                  正在加载更早的历史消息…
                </span>
              ) : hasMoreMessages && onLoadOlder ? (
                <button
                  type="button"
                  onClick={loadOlder}
                  className="inline-flex items-center gap-1.5 rounded-full border border-indigo-500/35 bg-indigo-500/10 hover:bg-indigo-500/20 px-3 py-1 text-[11px] font-medium text-indigo-200 transition cursor-pointer"
                >
                  <ArrowUp className="w-3 h-3" />
                  上滑或点击加载更早消息（已载入 {messages.length} / 共 {totalMessages} 条）
                </button>
              ) : (
                <span className="text-[10px] text-slate-600">已加载全部历史消息</span>
              )}
            </div>
          )}
          <div ref={rowsRef} className="space-y-4">
            {messages.length === 0 ? empty : messages.map(message => (
              <Fragment key={message.id}>
                {message.id === unreadDividerId && (
                  <div role="separator" aria-label="上次读到这里"
                    className="flex min-w-0 items-center gap-3 py-1 text-[11px] font-medium text-indigo-300">
                    <span className="h-px flex-1 bg-indigo-400/30" />
                    <span>上次读到这里 · 以下为新消息</span>
                    <span className="h-px flex-1 bg-indigo-400/30" />
                  </div>
                )}
                {children(message)}
              </Fragment>
            ))}
          </div>
        </div>
      </div>
      {showJump && (
        <button
          type="button"
          onClick={jumpToBottom}
          title="直达底部"
          aria-label="直达底部"
          className="absolute bottom-3 right-3 sm:right-5 grid size-10 place-items-center rounded-full border border-slate-600 bg-slate-800 text-slate-100 shadow-lg hover:bg-slate-700 focus-visible:outline-indigo-400 cursor-pointer"
        >
          <ArrowDown className="size-4" />
        </button>
      )}
    </div>
  )
}
