import { createContext, useContext } from 'react'

export interface SharedFilePreviewActions {
  isSharedFilePreviewOpen: boolean
  openSharedFilePreview: (relPath: string, trigger?: HTMLElement | null) => void
  closeSharedFilePreview: () => boolean
}

export const SharedFilePreviewContext = createContext<SharedFilePreviewActions | null>(null)

export function useSharedFilePreview(): SharedFilePreviewActions {
  const actions = useContext(SharedFilePreviewContext)
  if (!actions) throw new Error('SharedFilePreviewProvider is missing')
  return actions
}

export function useOptionalSharedFilePreview(): SharedFilePreviewActions | null {
  return useContext(SharedFilePreviewContext)
}
