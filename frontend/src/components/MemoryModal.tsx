import { useEffect, useState } from 'react'
import { BookOpen, Check, Eye, Pencil, Save, X } from 'lucide-react'
import { api } from '../api'
import { agentIdentity } from '../agentIdentity'
import { memoryTabs, projectBudget, type MemoryTab } from '../projectMemory'
import { MarkdownView } from './MarkdownView'
import type { Agent, ProjectMemory } from '../types'
import './memory-document.css'

interface Props {
  agent: Agent
  onClose: () => void
}

const LABELS: Record<string, string> = {
  'SOUL.md': '灵魂与角色 (SOUL)',
  'BOSS_TASTE.md': 'Master 品味 (公司共享)',
  'MEMORY.md': '长期记忆 (MEMORY)',
  'DECISIONS.md': '决策账本 (DECISIONS)',
}

function tabLabel(tab: MemoryTab) {
  return tab.project ? `项目 · ${tab.project.project_key}` : LABELS[tab.name] || tab.name
}

function ProjectInfo({ project, budget }: { project: ProjectMemory; budget: ReturnType<typeof projectBudget> }) {
  const { count, overSoft, overHard } = budget
  return (
    <section className="shrink-0 border-b border-slate-800 bg-slate-900/60 px-4 py-2 text-xs text-slate-400">
      <div className="flex items-center gap-x-3 gap-y-1 flex-wrap">
        <span className="min-w-0 truncate text-slate-200">指挥官 · {project.owner_name || project.owner_agent_id || '待指派'}</span>
        <span>{project.revision ? `版本 ${project.revision}` : '尚未发布'}</span>
        <span className={`ml-auto tabular-nums ${overHard ? 'text-rose-300' : overSoft ? 'text-amber-300' : 'text-slate-300'}`}>
          {count} / {project.hard_limit} 字
        </span>
      </div>
      {overHard ? (
        <p role="alert" className="mt-1 text-rose-300">草稿已保留，再精简 {count - project.hard_limit} 字即可发布。</p>
      ) : overSoft && (
        <p role="status" className="mt-1 text-amber-300">已超过建议的 {project.soft_limit} 字，建议将详细记录移至项目文档。</p>
      )}
      {project.revision > 0 && !project.exported && (
        <p role="status" className="mt-1 text-amber-300">版本 {project.revision} 已发布，共享文件导出失败。</p>
      )}
      {!!project.reminders.length && (
        <details className="mt-1.5 max-h-[14dvh] overflow-y-auto">
          <summary className="cursor-pointer text-indigo-300">有 {project.reminders.length} 个长话题待沉淀</summary>
          {project.reminders.map(r => (
            <p key={r.topic_id} className="mt-1 break-words">#{r.topic_id} {r.title} · {r.message_count} 条消息</p>
          ))}
        </details>
      )}
    </section>
  )
}

export function MemoryModal({ agent, onClose }: Props) {
  const [files, setFiles] = useState<MemoryTab[]>([])
  const [activeName, setActiveName] = useState('SOUL.md')
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const [conflicts, setConflicts] = useState<Record<string, 'stale' | ProjectMemory | undefined>>({})
  const [preview, setPreview] = useState(true)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [savedToast, setSavedToast] = useState(false)

  useEffect(() => {
    let active = true
    setLoading(true)
    setFiles([])
    setDrafts({})
    setConflicts({})
    setPreview(true)
    api
      .getAgentMemory(agent.id)
      .then((res) => {
        if (!active) return
        const tabs = memoryTabs(res.files || [], res.projects)
        setFiles(tabs)
        const first = tabs[0]
        if (first) setActiveName(first.name)
      })
      .catch((err) => { if (active) alert(err?.message || '读取记忆失败') })
      .finally(() => { if (active) setLoading(false) })
    return () => { active = false }
  }, [agent.id])

  const activeFile = files.find((f) => f.name === activeName)
  const project = activeFile?.project
  const conflict = conflicts[activeName]
  const draft = drafts[activeName] ?? activeFile?.content ?? ''
  const dirty = !!activeFile && draft !== activeFile.content
  const budget = project && projectBudget(draft, project)
  const canSave = dirty && !saving && !conflict && !budget?.overHard && (!project || !!draft.trim())

  function requestClose() {
    if (saving) return
    const unsaved = files.some(f => drafts[f.name] !== undefined && drafts[f.name] !== f.content)
    if (!unsaved || window.confirm('仍有未保存的草稿，确定放弃并关闭吗？')) onClose()
  }

  function selectFile(name: string) {
    if (name === activeName) return
    setActiveName(name)
    setPreview(true)
    setSavedToast(false)
  }

  function replaceProject(latest: ProjectMemory) {
    setFiles(prev => prev.map(f => f.name === activeName ? { ...f, project: latest, content: latest.content } : f))
  }

  async function loadLatest() {
    if (!project) return
    setSaving(true)
    try {
      const latest = await api.getProjectMemory(project.project_key)
      if (latest.revision <= project.revision) throw new Error('暂时无法获取更新的项目版本，请稍后重试。')
      setConflicts(prev => ({ ...prev, [activeName]: latest }))
    } catch (err: any) {
      alert(err?.message || '读取最新版本失败')
    } finally {
      setSaving(false)
    }
  }

  async function handleSave() {
    if (!canSave) return
    setSaving(true)
    try {
      if (project) {
        const latest = await api.saveProjectMemory(project.project_key, draft, project.revision)
        replaceProject(latest)
        setDrafts(prev => ({ ...prev, [activeName]: latest.content }))
      } else {
        await api.saveAgentMemory(agent.id, activeName, draft)
        setFiles(prev => prev.map(f => f.name === activeName ? { ...f, content: draft } : f))
      }
      setSavedToast(true)
      setTimeout(() => setSavedToast(false), 2000)
    } catch (err: any) {
      if (project && err?.status === 409) {
        setConflicts(prev => ({ ...prev, [activeName]: 'stale' }))
        setPreview(false)
      } else {
        alert(`保存失败：${err?.message || err}`)
      }
    } finally {
      setSaving(false)
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 bg-black/75 backdrop-blur-sm flex items-center justify-center p-3 sm:p-6"
      onClick={requestClose}
    >
      <div
        className="w-full max-w-4xl h-[82vh] flex flex-col rounded-2xl border border-slate-800 bg-[#12161f] shadow-2xl overflow-hidden"
        role="dialog"
        aria-modal="true"
        aria-label={`${agent.name} 的记忆`}
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="shrink-0 flex items-center justify-between border-b border-slate-800 px-5 py-3.5 bg-[#10141d]">
          <div className="flex min-w-0 items-center gap-2.5">
            <BookOpen className="w-4 h-4 shrink-0 text-indigo-400" />
            <div className="min-w-0">
              <h3 className="truncate text-sm font-semibold text-white" title={agent.name}>
                {agentIdentity(agent).displayName} · 长期活记忆笔记本
              </h3>
              <p className="text-[11px] text-slate-400">
                {project ? '项目总纲发布后，成员下次协作时生效。' : '活记忆会在任务开始时自动载入。'}
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={requestClose}
            disabled={saving}
            aria-label="关闭记忆笔记本"
            className="p-1.5 rounded-lg text-slate-400 hover:text-white hover:bg-slate-800 cursor-pointer"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        {/* Tabs */}
        <div className="shrink-0 flex flex-wrap items-center gap-2 border-b border-slate-800 px-4 py-2 bg-[#0e121a]">
          <div className="flex flex-1 basis-full sm:basis-0 min-w-0 gap-1.5 overflow-x-auto">
            {files.map((f) => (
              <button
                key={f.name}
                type="button"
                aria-pressed={activeName === f.name}
                disabled={saving}
                onClick={() => selectFile(f.name)}
                className={`shrink-0 rounded-lg px-3 py-1.5 text-xs font-medium transition cursor-pointer ${
                  activeName === f.name
                    ? 'bg-indigo-500/20 text-indigo-200 border border-indigo-500/35'
                    : 'text-slate-400 hover:text-slate-200 hover:bg-slate-800/60'
                }`}
              >
                {tabLabel(f)}
                {drafts[f.name] !== undefined && drafts[f.name] !== f.content && (
                  <span aria-hidden="true" className="ml-1 text-amber-300">•</span>
                )}
              </button>
            ))}
          </div>

          <div className="ml-auto flex items-center gap-1.5 shrink-0">
            <button
              type="button"
              disabled={!activeFile}
              onClick={() => setPreview((v) => !v)}
              className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800/70 px-2.5 py-1.5 text-xs text-slate-200 hover:bg-slate-800 cursor-pointer"
            >
              {preview ? <Pencil className="w-3.5 h-3.5" /> : <Eye className="w-3.5 h-3.5" />}
              <span>{preview ? '编辑' : '预览'}</span>
            </button>
            <button
              type="button"
              onClick={handleSave}
              disabled={!canSave}
              className="inline-flex items-center gap-1 rounded-lg bg-indigo-500 hover:bg-indigo-400 disabled:opacity-50 px-3 py-1.5 text-xs font-semibold text-white cursor-pointer"
            >
              {savedToast && !dirty ? <Check className="w-3.5 h-3.5" /> : <Save className="w-3.5 h-3.5" />}
              <span>{saving ? '处理中…' : project
                ? (savedToast && !dirty ? '已发布' : '发布总纲')
                : (savedToast && !dirty ? '已保存' : '保存')}</span>
            </button>
          </div>
        </div>

        {project && budget && <ProjectInfo project={project} budget={budget} />}
        {conflict && (
          <div className="shrink-0 border-b border-amber-400/20 bg-amber-500/10 px-4 py-2 text-xs text-amber-200">
            {conflict === 'stale' ? (
              <div role="alert" className="flex flex-wrap items-center justify-between gap-2">
                <span>总纲有更新，草稿已保留。请先核对新版。</span>
                <button type="button" disabled={saving} onClick={loadLatest} className="cursor-pointer underline">读取最新版本</button>
              </div>
            ) : (
              <>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span>已发布版本 {conflict.revision} · 请将改动合入草稿</span>
                  <button type="button" className="cursor-pointer underline" onClick={() => {
                    replaceProject(conflict)
                    setConflicts(prev => ({ ...prev, [activeName]: undefined }))
                  }}>已核对，保留草稿继续编辑</button>
                </div>
                <pre className="mt-2 max-h-[18dvh] overflow-auto whitespace-pre-wrap break-words text-slate-200">{conflict.content}</pre>
              </>
            )}
          </div>
        )}

        {/* Editor / Preview */}
        <div className="flex-1 min-h-0 overflow-hidden bg-[#0b0e14]">
          {loading ? (
            <div className="p-8 text-center text-xs text-slate-500">加载记忆文件中…</div>
          ) : !activeFile ? (
            <div className="p-8 text-center text-xs text-slate-500">暂无可用的记忆文件</div>
          ) : preview ? (
            <div key={activeName} className="h-full overflow-y-auto px-5 py-6 sm:px-9 sm:py-8">
              {draft.trim() ? <MarkdownView content={draft} className="memory-document" /> : (
                <p className="text-sm text-slate-400">这份记忆文件还是空的，点击「编辑」可开始记录。</p>
              )}
            </div>
          ) : (
            <textarea
              value={draft}
              readOnly={saving}
              aria-label={`编辑 ${project ? tabLabel(activeFile) : activeName}`}
              onChange={(e) => {
                setDrafts({ ...drafts, [activeName]: e.target.value })
                setSavedToast(false)
              }}
              className="w-full h-full resize-none bg-transparent p-5 font-mono text-xs sm:text-sm text-slate-200 leading-relaxed outline-none"
              spellCheck={false}
              placeholder={project ? '记录当前方向、项目红线、已生效决策与依据、接口、未决项和文档索引…' : `在此维护 ${activeName}…`}
            />
          )}
        </div>
      </div>
    </div>
  )
}
