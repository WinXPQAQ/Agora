import { useEffect, useState } from 'react'
import { transport } from '../transport'
import type { Agent } from '../types'

export interface AvatarDraft {
  url: string
  description: string
  file: File | null
}

interface Props {
  draft: AvatarDraft
  onChange: (draft: AvatarDraft) => void
  peers: Agent[]
}

export function AvatarFields({ draft, onChange, peers }: Props) {
  const [localUrl, setLocalUrl] = useState('')
  useEffect(() => {
    const url = draft.file ? URL.createObjectURL(draft.file) : ''
    setLocalUrl(url)
    return () => { if (url) URL.revokeObjectURL(url) }
  }, [draft.file])
  const preview = localUrl || transport.resolveMediaUrl(draft.url)
  const descriptions = peers.filter((a) => a.avatar_description)
  return (
    <div className="space-y-2 text-xs">
      <div className="flex items-center gap-3">
        {preview && <img src={preview} alt="头像预览" className="h-12 w-12 shrink-0 rounded-xl object-cover" />}
        <label className="min-w-0 flex-1 text-slate-400">
          头像图片（PNG、JPEG 或 WebP，最多 5 MiB）
          <input type="file" accept="image/png,image/jpeg,image/webp" className="mt-1 block w-full text-xs file:mr-2 file:rounded file:bg-slate-700 file:px-2 file:py-1 file:text-white"
            onChange={(event) => {
              const file = event.currentTarget.files?.[0]
              event.currentTarget.value = ''
              if (!file) return
              if (file.size > 5 * 1024 * 1024) { alert('头像图片超过 5 MiB'); return }
              onChange({ ...draft, file })
            }} />
        </label>
        {(draft.url || draft.file) && (
          <button type="button" className="shrink-0 text-slate-300" onClick={() => onChange({ ...draft, url: '', file: null })}>移除图片</button>
        )}
      </div>
      <label className="block text-slate-400">
        头像描述
        <textarea rows={2} maxLength={500} value={draft.description}
          placeholder="描述角色的发色、外形或神态，让同事能一眼认出你"
          className="mt-1 block w-full rounded-xl border border-slate-800 bg-[#0b0e14] px-3 py-2 text-slate-100"
          onChange={(event) => onChange({ ...draft, description: event.target.value })} />
      </label>
      {descriptions.length > 0 && (
        <details open className="rounded-lg bg-slate-900/70 px-3 py-2 text-slate-400">
          <summary className="cursor-pointer">团队已有头像描述（{descriptions.length}）</summary>
          <dl className="mt-2 max-h-24 space-y-1 overflow-y-auto">
            {descriptions.map((a) => (
              <div key={a.id}><dt className="inline font-medium text-slate-200">{a.name}</dt>{' · '}<dd className="inline">{a.avatar_description}</dd></div>
            ))}
          </dl>
        </details>
      )}
    </div>
  )
}
