import { createContext, useCallback, useContext, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { X } from 'lucide-react'
import { agentIdentity } from '../agentIdentity'
import { transport } from '../transport'
import type { Agent } from '../types'

interface AvatarPreviewActions {
  isAvatarPreviewOpen: boolean
  openAvatarPreview: (agent: Agent, trigger: HTMLButtonElement) => void
  closeAvatarPreview: () => boolean
}

const AvatarPreviewContext = createContext<AvatarPreviewActions | null>(null)

export function useAvatarPreview() {
  const actions = useContext(AvatarPreviewContext)
  if (!actions) throw new Error('AvatarPreviewProvider is missing')
  return actions
}

export function AvatarPreviewProvider({ children }: { children: ReactNode }) {
  const [agent, setAgent] = useState<Agent | null>(null)
  const dialogRef = useRef<HTMLDialogElement>(null)
  const triggerRef = useRef<HTMLButtonElement | null>(null)
  const openAvatarPreview = useCallback((profile: Agent, trigger: HTMLButtonElement) => {
    triggerRef.current = trigger
    setAgent(profile)
  }, [])
  const closeAvatarPreview = useCallback(() => {
    const dialog = dialogRef.current
    if (!dialog?.open) return false
    dialog.close()
    setAgent(null)
    triggerRef.current?.focus({ preventScroll: true })
    triggerRef.current = null
    return true
  }, [])
  const isAvatarPreviewOpen = agent !== null
  const actions = useMemo(() => ({ isAvatarPreviewOpen, openAvatarPreview, closeAvatarPreview }), [isAvatarPreviewOpen, openAvatarPreview, closeAvatarPreview])

  useLayoutEffect(() => {
    if (agent && !dialogRef.current?.open) dialogRef.current?.showModal()
  }, [agent])

  const identity = agent && agentIdentity(agent)
  return (
    <AvatarPreviewContext.Provider value={actions}>
      {children}
      {agent && identity && (
        <dialog ref={dialogRef} aria-label={`${agent.name} 的头像预览`}
          className="fixed inset-0 m-0 h-dvh max-h-none w-full max-w-none flex-col overflow-y-auto overscroll-contain border-0 bg-transparent px-4 pt-16 pb-7 text-slate-100 open:flex backdrop:bg-black/85 backdrop:backdrop-blur-sm"
          onCancel={(event) => { event.preventDefault(); closeAvatarPreview() }}
          onClick={(event) => { if (event.target === event.currentTarget) closeAvatarPreview() }}>
          <button type="button" aria-label="关闭头像预览" onClick={closeAvatarPreview} autoFocus
            className="fixed top-[max(0.75rem,env(safe-area-inset-top))] right-[max(0.75rem,env(safe-area-inset-right))] z-10 grid size-11 cursor-pointer place-items-center rounded-full bg-slate-900/80 text-slate-100 ring-1 ring-white/20 hover:bg-slate-700 focus-visible:outline-2 focus-visible:outline-white">
            <X aria-hidden="true" className="size-5" />
          </button>
          <figure className="pointer-events-none m-auto flex max-w-[85vw] flex-col items-center gap-4">
            <img src={transport.resolveMediaUrl(agent.avatar_url)} alt={`${agent.name} 的头像`}
              onLoad={({ currentTarget: photo }) => {
                photo.style.setProperty('--portrait-ratio', String(photo.naturalWidth / photo.naturalHeight))
              }}
              className="pointer-events-auto block h-auto max-h-[72dvh] w-[min(85vw,calc(72dvh*var(--portrait-ratio,1)))] max-w-full rounded-2xl bg-white object-contain shadow-2xl" />
            <figcaption className="pointer-events-auto max-w-full text-center [overflow-wrap:anywhere]">
              <h2 className={`text-xl font-semibold leading-tight ${identity.nameColorClass}`}>{identity.displayName}</h2>
              {identity.subtitle && <p className={`mt-1 text-xs font-medium ${identity.colorClass}`}>{identity.subtitle}</p>}
              {agent.name !== identity.displayName && <p className="mt-2 text-xs text-slate-400">{agent.name}</p>}
              {agent.avatar_description && <p className="mx-auto mt-2 max-w-prose text-sm leading-relaxed text-slate-200">{agent.avatar_description}</p>}
            </figcaption>
          </figure>
        </dialog>
      )}
    </AvatarPreviewContext.Provider>
  )
}
