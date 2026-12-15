import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { AlertCircle, Check, Copy, Download, File as FileIcon, FileCode, FileText, Image as ImageIcon, Loader2, X } from 'lucide-react'
import { api } from '../api'
import { transport } from '../transport'
import type { SharedFilePayload } from '../types'
import { MarkdownView } from './MarkdownView'
import { SharedFilePreviewContext } from './sharedFilePreviewContext'

export { useOptionalSharedFilePreview, useSharedFilePreview } from './sharedFilePreviewContext'

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

function fileBasename(relPath: string): string {
  const parts = relPath.split('/').filter(Boolean)
  return parts[parts.length - 1] || relPath
}

async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // Fallback below
  }
  try {
    const area = document.createElement('textarea')
    area.value = text
    area.style.position = 'fixed'
    area.style.opacity = '0'
    document.body.appendChild(area)
    area.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(area)
    return ok
  } catch {
    return false
  }
}

export function SharedFilePreviewProvider({ children }: { children: ReactNode }) {
  const [relPath, setRelPath] = useState<string | null>(null)
  const [file, setFile] = useState<SharedFilePayload | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [copied, setCopied] = useState(false)

  const dialogRef = useRef<HTMLDialogElement>(null)
  const triggerRef = useRef<HTMLElement | null>(null)
  const copyTimerRef = useRef<number | null>(null)

  const openSharedFilePreview = useCallback((nextRelPath: string, trigger?: HTMLElement | null) => {
    if (trigger && !dialogRef.current?.contains(trigger)) {
      triggerRef.current = trigger
    }
    setRelPath(nextRelPath)
    setCopied(false)
  }, [])

  const closeSharedFilePreview = useCallback(() => {
    const dialog = dialogRef.current
    if (!dialog?.open && relPath === null) return false
    if (dialog?.open) dialog.close()
    setRelPath(null)
    setFile(null)
    setError('')
    setLoading(false)
    setCopied(false)
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current)
      copyTimerRef.current = null
    }
    const trigger = triggerRef.current
    triggerRef.current = null
    if (trigger && trigger.isConnected) {
      trigger.focus({ preventScroll: true })
    }
    return true
  }, [relPath])

  const isSharedFilePreviewOpen = relPath !== null
  const actions = useMemo(
    () => ({ isSharedFilePreviewOpen, openSharedFilePreview, closeSharedFilePreview }),
    [isSharedFilePreviewOpen, openSharedFilePreview, closeSharedFilePreview]
  )

  useLayoutEffect(() => {
    if (relPath !== null && !dialogRef.current?.open) {
      dialogRef.current?.showModal()
    }
  }, [relPath])

  useEffect(() => {
    if (!relPath) return
    const controller = new AbortController()
    setLoading(true)
    setError('')
    setFile(null)
    api
      .getSharedFile(relPath, controller.signal)
      .then((payload) => {
        if (!controller.signal.aborted) {
          setFile(payload)
        }
      })
      .catch((err: any) => {
        if (controller.signal.aborted || err?.name === 'AbortError') return
        setError(err?.message || '无法加载共享文件')
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setLoading(false)
        }
      })
    return () => controller.abort()
  }, [relPath])

  const displayName = file?.name || (relPath ? fileBasename(relPath) : '')
  const displayRelPath = file?.rel_path || relPath || ''
  const rawUrl = file ? transport.resolveMediaUrl(file.raw_url) : ''
  const downloadUrl = file
    ? transport.resolveMediaUrl(`${file.raw_url}${file.raw_url.includes('?') ? '&' : '?'}download=1`)
    : ''
  const isImage = file?.kind === 'image'

  const handleCopy = async () => {
    if (!file || (file.kind !== 'text' && file.kind !== 'markdown')) return
    const ok = await copyText(file.content)
    if (!ok) return
    setCopied(true)
    if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current)
    copyTimerRef.current = window.setTimeout(() => {
      setCopied(false)
      copyTimerRef.current = null
    }, 2000)
  }

  const KindIcon =
    file?.kind === 'image'
      ? ImageIcon
      : file?.kind === 'markdown'
      ? FileText
      : file?.kind === 'text'
      ? FileCode
      : FileIcon

  return (
    <SharedFilePreviewContext.Provider value={actions}>
      {children}
      {relPath !== null && (
        <dialog
          ref={dialogRef}
          aria-label={`${displayName} 文件预览`}
          className="fixed inset-0 m-0 h-dvh max-h-none w-full max-w-none flex-col overflow-hidden border-0 bg-transparent p-3 sm:p-6 text-slate-100 open:flex backdrop:bg-black/85 backdrop:backdrop-blur-sm"
          onCancel={(event) => {
            event.preventDefault()
            closeSharedFilePreview()
          }}
          onClick={(event) => {
            if (event.target === event.currentTarget) closeSharedFilePreview()
          }}
        >
          {isImage ? (
            <div
              className="flex h-full w-full flex-col"
              onClick={(event) => {
                if (event.target === event.currentTarget) closeSharedFilePreview()
              }}
            >
              {/* Floating frosted top bar */}
              <div className="mx-auto flex w-full max-w-5xl shrink-0 items-center justify-between gap-3 rounded-2xl border border-white/10 bg-slate-900/80 px-4 py-2.5 backdrop-blur-md shadow-xl">
                <div className="flex min-w-0 items-center gap-2.5">
                  <ImageIcon aria-hidden="true" className="size-4 shrink-0 text-indigo-400" />
                  <div className="min-w-0">
                    <div className="truncate text-sm font-semibold text-white">{displayName}</div>
                    <div className="truncate font-mono text-[11px] text-slate-400" title={displayRelPath}>
                      /company/shared/{displayRelPath} · {formatSize(file.size)}
                    </div>
                  </div>
                </div>
                <div className="flex shrink-0 items-center gap-2">
                  <a
                    href={downloadUrl}
                    download={file.name}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-white/15 bg-slate-800/80 px-3 py-1.5 text-xs font-medium text-slate-100 hover:bg-slate-700 transition"
                  >
                    <Download aria-hidden="true" className="size-3.5" />
                    <span className="hidden sm:inline">下载原文件</span>
                  </a>
                  <button
                    type="button"
                    aria-label="关闭文件预览"
                    autoFocus
                    onClick={closeSharedFilePreview}
                    className="grid size-9 cursor-pointer place-items-center rounded-full bg-slate-800/80 text-slate-100 ring-1 ring-white/15 hover:bg-slate-700 focus-visible:outline-2 focus-visible:outline-white"
                  >
                    <X aria-hidden="true" className="size-4" />
                  </button>
                </div>
              </div>

              {/* Centered full-res uncropped image */}
              <div
                className="flex flex-1 min-h-0 items-center justify-center pt-4 pb-2"
                onClick={(event) => {
                  if (event.target === event.currentTarget) closeSharedFilePreview()
                }}
              >
                <img
                  src={rawUrl}
                  alt={file.name}
                  className="block max-h-[80dvh] max-w-[92vw] rounded-2xl bg-slate-950/60 object-contain shadow-2xl ring-1 ring-white/10"
                />
              </div>
            </div>
          ) : (
            <div
              className="m-auto flex max-h-[88dvh] w-full max-w-5xl flex-col overflow-hidden rounded-2xl border border-slate-800 bg-[#12161f] shadow-2xl"
              onClick={(event) => event.stopPropagation()}
            >
              {/* Header */}
              <div className="flex shrink-0 items-center justify-between gap-3 border-b border-slate-800 bg-[#10141d] px-4 py-3 sm:px-5">
                <div className="flex min-w-0 items-center gap-2.5">
                  <KindIcon aria-hidden="true" className="size-4 shrink-0 text-indigo-400" />
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <h2 className="truncate text-sm font-semibold text-white">{displayName}</h2>
                      {file && (
                        <span className="shrink-0 rounded bg-slate-800 px-1.5 py-0.5 text-[11px] text-slate-400">
                          {formatSize(file.size)}
                        </span>
                      )}
                      {file && (file.kind === 'markdown' || file.kind === 'text') && file.truncated && (
                        <span className="shrink-0 rounded bg-amber-500/15 px-1.5 py-0.5 text-[11px] font-medium text-amber-300">
                          已截断 (512KB)
                        </span>
                      )}
                    </div>
                    <p className="truncate font-mono text-[11px] text-slate-400" title={displayRelPath}>
                      /company/shared/{displayRelPath}
                    </p>
                  </div>
                </div>
                <div className="flex shrink-0 items-center gap-2">
                  {file && (file.kind === 'text' || file.kind === 'markdown') && (
                    <button
                      type="button"
                      onClick={handleCopy}
                      className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800/80 px-2.5 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-700 transition"
                    >
                      {copied ? (
                        <>
                          <Check aria-hidden="true" className="size-3.5 text-emerald-400" />
                          <span>已复制</span>
                        </>
                      ) : (
                        <>
                          <Copy aria-hidden="true" className="size-3.5" />
                          <span>复制</span>
                        </>
                      )}
                    </button>
                  )}
                  {file && (
                    <a
                      href={downloadUrl}
                      download={file.name}
                      className="inline-flex items-center gap-1.5 rounded-lg border border-indigo-500/30 bg-indigo-500/15 px-2.5 py-1.5 text-xs font-medium text-indigo-200 hover:bg-indigo-500/25 transition"
                    >
                      <Download aria-hidden="true" className="size-3.5" />
                      <span>下载原文件</span>
                    </a>
                  )}
                  <button
                    type="button"
                    aria-label="关闭文件预览"
                    autoFocus
                    onClick={closeSharedFilePreview}
                    className="grid size-8 cursor-pointer place-items-center rounded-lg text-slate-400 hover:bg-slate-800 hover:text-white transition"
                  >
                    <X aria-hidden="true" className="size-4" />
                  </button>
                </div>
              </div>

              {/* Body */}
              <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
                {loading && (
                  <div className="flex flex-col items-center justify-center gap-3 py-20 text-slate-400">
                    <Loader2 aria-hidden="true" className="size-6 animate-spin text-indigo-400" />
                    <span className="text-xs">正在加载文件…</span>
                  </div>
                )}

                {!loading && error && (
                  <div className="flex flex-col items-center justify-center gap-3 px-6 py-16 text-center">
                    <AlertCircle aria-hidden="true" className="size-8 text-rose-400" />
                    <div className="text-sm font-medium text-rose-200">无法预览此共享文件</div>
                    <p className="max-w-md text-xs text-slate-400">{error}</p>
                  </div>
                )}

                {!loading && !error && file?.kind === 'markdown' && (
                  <div className="px-5 py-5 sm:px-8 sm:py-6">
                    {file.truncated && (
                      <div className="mb-4 rounded-lg border border-amber-500/30 bg-amber-500/10 px-3.5 py-2 text-xs text-amber-200">
                        文件超过 512KB，当前仅预览前 512KB 内容，请点击右上角「下载原文件」查看完整内容。
                      </div>
                    )}
                    <MarkdownView content={file.content} />
                  </div>
                )}

                {!loading && !error && file?.kind === 'text' && (
                  <div className="flex flex-col">
                    {file.truncated && (
                      <div className="border-b border-amber-500/30 bg-amber-500/10 px-4 py-2 text-xs text-amber-200">
                        文件超过 512KB，当前仅预览前 512KB 内容，请点击右上角「下载原文件」查看完整内容。
                      </div>
                    )}
                    <pre className="m-0 overflow-x-auto bg-[#080b10] p-4 sm:p-5 font-mono text-xs sm:text-[13px] leading-relaxed text-slate-200 whitespace-pre">
                      <code>{file.content}</code>
                    </pre>
                  </div>
                )}

                {!loading && !error && file?.kind === 'binary' && (
                  <div className="flex flex-col items-center justify-center gap-4 px-6 py-16 text-center">
                    <div className="grid size-14 place-items-center rounded-2xl bg-slate-800/80 text-indigo-300 ring-1 ring-slate-700">
                      <FileIcon aria-hidden="true" className="size-7" />
                    </div>
                    <div className="space-y-1">
                      <div className="text-sm font-semibold text-white">{file.name}</div>
                      <div className="text-xs text-slate-400">
                        {file.mime} · {formatSize(file.size)}
                      </div>
                      <p className="text-xs text-slate-500">此文件类型不支持在线预览，请下载后查看。</p>
                    </div>
                    <a
                      href={downloadUrl}
                      download={file.name}
                      className="inline-flex items-center gap-2 rounded-xl bg-indigo-600 px-4 py-2 text-sm font-medium text-white hover:bg-indigo-500 transition shadow-lg shadow-indigo-950/50"
                    >
                      <Download aria-hidden="true" className="size-4" />
                      <span>下载原文件</span>
                    </a>
                  </div>
                )}
              </div>
            </div>
          )}
        </dialog>
      )}
    </SharedFilePreviewContext.Provider>
  )
}
