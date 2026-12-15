import { useEffect, useState, type FormEvent } from 'react'
import {
  Activity,
  Bell,
  BookOpen,
  CalendarClock,
  Check,
  Copy,
  Cpu,
  Download,
  ExternalLink,
  Eye,
  EyeOff,
  Fingerprint,
  Globe,
  KeyRound,
  PauseCircle,
  Play,
  PlayCircle,
  Plus,
  RefreshCw,
  Send,
  Server,
  Shield,
  Smartphone,
  Sparkles,
  Square,
  Trash2,
  UserPlus,
  X,
  Zap,
} from 'lucide-react'
import { api } from '../api'
import { agentDisplayName, isRemoteOffline } from '../agentIdentity'
import { transport, type TransportSnapshot } from '../transport'
import { MemoryModal } from './MemoryModal'
import { PreviewableAgentAvatar } from './AgentAvatar'
import { AgentIdentity } from './AgentIdentity'
import { DecisionAuthorityFields } from './DecisionAuthorityFields'
import { AvatarFields, type AvatarDraft } from './AvatarFields'
import type {
  Agent,
  HermesStatus,
  NotificationConfig,
  NotificationLog,
  PasskeyItem,
  QuotaSnapshot,
  Rhythm,
  SystemState,
} from '../types'

interface Props {
  agents: Agent[]
  systemState: SystemState | null
  quotas?: QuotaSnapshot | null
  onQuotasUpdated?: (q: QuotaSnapshot) => void
  onRefreshSystem: () => void
  onAgentSaved: (agent: Agent, hired?: boolean) => void
  onOpenDm: (agentId: string) => void
  onOpenTopic?: (channelId: number, topicId: number) => void
}

function AgentStatusBadge({ agent }: { agent: Agent }) {
  const offline = isRemoteOffline(agent)
  const working = !offline && agent.status === 'working'
  const label = offline ? '离线'
    : working ? '工作中'
    : agent.status === 'error' ? '故障'
    : agent.status === 'paused' ? '已暂停' : '空闲'
  return (
    <span
      className={`shrink-0 inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-medium ${
        working ? 'bg-emerald-500/15 text-emerald-300 border border-emerald-500/30' : 'bg-slate-800 text-slate-400'
      }`}
    >
      <span className={`w-1.5 h-1.5 rounded-full ${working ? 'bg-emerald-400 animate-pulse' : 'bg-slate-500'}`} />
      {label}
    </span>
  )
}

function fmtReset(iso: string | null): string {
  if (!iso) return ''
  const ts = Date.parse(iso)
  if (!Number.isFinite(ts)) return iso
  const diffMin = Math.max(0, Math.round((ts - Date.now()) / 60000))
  if (diffMin < 60) return `${diffMin}m 后重置`
  const h = Math.floor(diffMin / 60)
  const m = diffMin % 60
  if (h < 24) return `${h}h${m ? `${m}m` : ''} 后重置`
  const d = Math.floor(h / 24)
  return `${d}天${h % 24}h 后重置`
}

function pctBarColor(pct: number): string {
  if (pct <= 15) return 'bg-rose-500'
  if (pct <= 40) return 'bg-amber-400'
  return 'bg-emerald-400'
}

function pctTextColor(pct: number): string {
  if (pct <= 15) return 'text-rose-300'
  if (pct <= 40) return 'text-amber-300'
  return 'text-emerald-300'
}

const AVATAR_COLORS = ['#6366f1', '#a855f7', '#0ea5e9', '#10b981', '#f59e0b', '#ec4899', '#14b8a6']
const EMPTY_AVATAR: AvatarDraft = { url: '', description: '', file: null }

export function TeamOpsView({
  agents,
  systemState,
  quotas: externalQuotas,
  onQuotasUpdated,
  onRefreshSystem,
  onAgentSaved,
  onOpenDm,
  onOpenTopic,
}: Props) {
  const [passkeys, setPasskeys] = useState<PasskeyItem[]>([])
  const [pkLabel, setPkLabel] = useState('')
  const [pkBusy, setPkBusy] = useState(false)
  const [memoryAgent, setMemoryAgent] = useState<Agent | null>(null)

  // Quotas & Hermes
  const [localQuotas, setLocalQuotas] = useState<QuotaSnapshot | null>(externalQuotas || null)
  const [refreshingQuotas, setRefreshingQuotas] = useState(false)
  const [hermes, setHermes] = useState<HermesStatus | null>(null)
  const [hermesAuthUrl, setHermesAuthUrl] = useState('')
  const [hermesCallbackInput, setHermesCallbackInput] = useState('')
  const [hermesBusy, setHermesBusy] = useState(false)
  const [hermesMsg, setHermesMsg] = useState('')

  useEffect(() => {
    if (externalQuotas) setLocalQuotas(externalQuotas)
  }, [externalQuotas])

  const quotas = externalQuotas || localQuotas

  // Rhythms
  const [rhythms, setRhythms] = useState<Rhythm[]>([])
  const [runningRhythmId, setRunningRhythmId] = useState<number | null>(null)

  // Private ntfy Push Config
  const [notifCfg, setNotifCfg] = useState<NotificationConfig | null>(null)
  const [notifLogs, setNotifLogs] = useState<NotificationLog[]>([])
  const [showToken, setShowToken] = useState(false)
  const [copiedToken, setCopiedToken] = useState(false)
  const [testingPush, setTestingPush] = useState(false)
  const [pushResult, setPushResult] = useState('')

  // Legacy import & releases
  const [importMsg, setImportMsg] = useState('')
  const [releaseInfo, setReleaseInfo] = useState<any>(null)
  const [watchdog, setWatchdog] = useState<any>(null)
  const [checkingWd, setCheckingWd] = useState(false)
  const [net, setNet] = useState<TransportSnapshot>(() => transport.getSnapshot())

  useEffect(() => transport.subscribe(setNet), [])

  // Hire modal
  const [showHire, setShowHire] = useState(false)
  const [editingAgent, setEditingAgent] = useState<Agent | null>(null)
  const [avatar, setAvatar] = useState<AvatarDraft>(EMPTY_AVATAR)
  const [hireForm, setHireForm] = useState({
    name: '',
    role_title: '',
    provider: 'agy',
    model: 'gemini-4-neon-high',
    runtime_mode: 'host',
    container_name: '',
    cwd: '/home/xp/ai-corp',
    avatar_color: '#10b981',
    persona: '',
    can_submit_decision: false,
    reports_to: '',
  })
  const [hireBusy, setHireBusy] = useState(false)

  async function loadAll() {
    const [pks, rhs, ncfg, nlogs, rels, wd, qs, hm] = await Promise.allSettled([
      api.listPasskeys(),
      api.listRhythms(),
      api.getNotificationConfig(),
      api.listNotificationLogs(),
      api.latestReleases(),
      api.getWatchdog(),
      api.getQuotas(),
      api.getHermesStatus(),
    ])
    if (pks.status === 'fulfilled') setPasskeys(pks.value)
    if (rhs.status === 'fulfilled') setRhythms(rhs.value)
    if (ncfg.status === 'fulfilled') setNotifCfg(ncfg.value)
    if (nlogs.status === 'fulfilled') setNotifLogs(nlogs.value)
    if (rels.status === 'fulfilled') setReleaseInfo(rels.value)
    if (wd.status === 'fulfilled') setWatchdog(wd.value)
    if (qs.status === 'fulfilled') {
      setLocalQuotas(qs.value)
      onQuotasUpdated?.(qs.value)
    }
    if (hm.status === 'fulfilled') {
      setHermes(hm.value)
      if (hm.value.auth_pending && hm.value.auth_url) setHermesAuthUrl(hm.value.auth_url)
    }
  }

  async function handleRefreshQuotas() {
    setRefreshingQuotas(true)
    try {
      const q = await api.refreshQuotas()
      setLocalQuotas(q)
      onQuotasUpdated?.(q)
    } catch (err: any) {
      alert(`刷新额度失败：${err?.message || err}`)
    } finally {
      setRefreshingQuotas(false)
    }
  }

  async function handleStartHermesAuth() {
    setHermesBusy(true)
    setHermesMsg('')
    try {
      const res = await api.startHermesGoogleAuth()
      setHermesAuthUrl(res.auth_url)
      setHermesMsg('请点击下方链接登录 Google AI Ultra 账号，跳转后把地址栏完整 http://127.0.0.1:... 链接复制粘贴回来。')
    } catch (err: any) {
      setHermesMsg(`发起授权失败：${err?.message || err}`)
    } finally {
      setHermesBusy(false)
    }
  }

  async function handleCompleteHermesAuth() {
    const cb = hermesCallbackInput.trim()
    if (!cb) return
    setHermesBusy(true)
    setHermesMsg('')
    try {
      const res = await api.completeHermesGoogleAuth(cb)
      setHermes(res.status)
      setHermesAuthUrl('')
      setHermesCallbackInput('')
      setHermesMsg(`✅ 已成功绑定 Google AI Ultra (${res.email || 'OK'})，默认模型为 gemini-4-neon（可按需自主切档）！`)
      api.refreshQuotas().then((q) => {
        setLocalQuotas(q)
        onQuotasUpdated?.(q)
      }).catch(() => {})
    } catch (err: any) {
      setHermesMsg(`绑定失败：${err?.message || err}`)
    } finally {
      setHermesBusy(false)
    }
  }

  async function handleSwitchMasterBrain(provider: 'agy' | 'hermes', model?: string) {
    setHermesBusy(true)
    setHermesMsg('')
    try {
      const targetModel = model || (provider === 'hermes' ? 'gemini-4-neon' : 'gemini-4-neon-high')
      const st = await api.switchMasterProvider(provider, targetModel)
      setHermes(st)
      onRefreshSystem()
      setHermesMsg(
        provider === 'hermes'
          ? `✅ Agora 总管已切换至 Hermes Agent (${targetModel} · Google AI Ultra 独立额度池)，原 Agy 会话已安全保留！`
          : '✅ Agora 总管已切回 Agy 原生运行时，原会话已恢复！'
      )
    } catch (err: any) {
      setHermesMsg(`切换失败：${err?.message || err}`)
    } finally {
      setHermesBusy(false)
    }
  }

  useEffect(() => {
    loadAll()
  }, [])

  async function handleRegisterPasskey() {
    setPkBusy(true)
    try {
      const label = pkLabel.trim() || `${navigator.platform || 'Device'} Passkey`
      await api.registerPasskey(label)
      setPkLabel('')
      setPasskeys(await api.listPasskeys())
    } catch (err: any) {
      alert(`绑定 Passkey 失败：${err?.message || err}`)
    } finally {
      setPkBusy(false)
    }
  }

  async function handleDeletePasskey(id: string) {
    if (!confirm('确认移除这枚通行密钥？')) return
    await api.deletePasskey(id)
    setPasskeys(await api.listPasskeys())
  }

  async function handleTogglePause() {
    if (!systemState) return
    await api.setGlobalPause(!systemState.global_paused)
    onRefreshSystem()
  }

  async function handleSwitchMode(mode: 'sandbox' | 'live') {
    if (
      mode === 'live' &&
      !confirm('切换到 Live 模式后，员工将使用宿主机或容器内的真实运行环境。继续？')
    ) {
      return
    }
    await api.setRuntimeMode(mode)
    onRefreshSystem()
  }

  async function handleImportLegacy() {
    try {
      const res = await api.importLegacySessions()
      setImportMsg(`已同步 ${res.imported} 位员工会话${res.agent_ids.length ? ` (${res.agent_ids.join(', ')})` : ''}`)
      setTimeout(() => setImportMsg(''), 5000)
    } catch (err: any) {
      alert(`同步失败：${err?.message || err}`)
    }
  }

  async function handleToggleRhythm(r: Rhythm) {
    try {
      const updated = await api.patchRhythm(r.id, { enabled: !r.enabled })
      setRhythms((prev) => prev.map((x) => (x.id === r.id ? updated : x)))
    } catch (err: any) {
      alert(err?.message || '切换失败')
    }
  }

  async function handleRunRhythm(r: Rhythm) {
    setRunningRhythmId(r.id)
    try {
      const res = await api.runRhythm(r.id)
      const list = await api.listRhythms()
      setRhythms(list)
      if (onOpenTopic && res.topic_id) {
        onOpenTopic(res.channel_id || r.target_channel_id, res.topic_id)
      }
    } catch (err: any) {
      alert(err?.message || '触发失败')
    } finally {
      setRunningRhythmId(null)
    }
  }

  async function handleUpdateNotif(patch: Partial<NotificationConfig>) {
    if (!notifCfg) return
    try {
      const updated = await api.saveNotificationConfig({ ...notifCfg, ...patch })
      setNotifCfg(updated)
    } catch (err: any) {
      alert(err?.message || '保存推送设置失败')
    }
  }

  async function handleTestPush() {
    setTestingPush(true)
    setPushResult('')
    try {
      const res = await api.testNotification()
      setPushResult(res.ok ? `推送成功：${res.detail}` : `推送失败：${res.detail}`)
      setNotifLogs(await api.listNotificationLogs())
    } catch (err: any) {
      setPushResult(`推送失败：${err?.message || err}`)
    } finally {
      setTestingPush(false)
    }
  }

  async function saveProfile(e: FormEvent) {
    e.preventDefault()
    if (hireBusy) return
    const name = hireForm.name.trim()
    if (!editingAgent && (!/^[^_\s]+_[^_\s]+_[^_\s]+$/u.test(name) || /agora/i.test(name))) {
      alert('请按 模型_项目_自选名 填写，不可含空格或 Agora。')
      return
    }
    if (!editingAgent && agents.some((a) => a.name.toLowerCase() === name.toLowerCase())) {
      alert('员工名称已被使用。')
      return
    }
    setHireBusy(true)
    try {
      const avatar_url = avatar.file ? (await api.uploadAvatar(avatar.file)).avatar_url : avatar.url
      const profile = { avatar_url, avatar_description: avatar.description.trim() }
      if (editingAgent) {
        onAgentSaved(await api.updateAgent(editingAgent.id, profile))
        setEditingAgent(null)
        return
      }
      const { api_token: _token, ...created } = await api.hireAgent({ ...hireForm, name, ...profile })
      onAgentSaved(created, true)
      setShowHire(false)
      setHireForm({
        name: '',
        role_title: '',
        provider: 'agy',
        model: 'gemini-4-neon-high',
        runtime_mode: 'host',
        container_name: '',
        cwd: '/home/xp/ai-corp',
        avatar_color: AVATAR_COLORS[Math.floor(Math.random() * AVATAR_COLORS.length)],
        persona: '',
        can_submit_decision: false,
        reports_to: '',
      })
    } catch (err: any) {
      alert(`保存失败：${err?.message || err}`)
    } finally {
      setHireBusy(false)
    }
  }

  return (
    <div className="flex flex-col h-full bg-[#0c0f14] overflow-y-auto">
      <header className="shrink-0 flex flex-wrap items-center justify-between gap-3 border-b border-slate-800/80 px-5 py-3.5 bg-[#10141d]">
        <div>
          <h2 className="text-base font-semibold text-white">Team & Ops · 专家花名册与宿主机中控</h2>
          <p className="text-xs text-slate-400">10 秒扩编、活记忆笔记本、定期 1:1 节律与私有离线推送</p>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={handleTogglePause}
            className={`inline-flex items-center gap-1.5 rounded-xl border px-3 py-2 text-xs font-medium transition cursor-pointer ${
              systemState?.global_paused
                ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-200 hover:bg-emerald-500/25'
                : 'border-amber-500/40 bg-amber-500/15 text-amber-200 hover:bg-amber-500/25'
            }`}
          >
            {systemState?.global_paused ? (
              <>
                <PlayCircle className="w-4 h-4" />
                恢复全公司运行
              </>
            ) : (
              <>
                <PauseCircle className="w-4 h-4" />
                全公司紧急暂停
              </>
            )}
          </button>

          <button
            type="button"
            onClick={() => { setAvatar(EMPTY_AVATAR); setShowHire(true) }}
            className="inline-flex items-center gap-1.5 rounded-xl bg-indigo-500 hover:bg-indigo-400 px-3.5 py-2 text-xs font-semibold text-white shadow-lg shadow-indigo-500/20 transition cursor-pointer"
          >
            <UserPlus className="w-4 h-4" />
            招新专家
          </button>
        </div>
      </header>

      <div className="p-4 sm:p-6 space-y-6 max-w-5xl">
        {/* Live Model Quotas Dashboard (Auto-refreshed every 5 min) */}
        <section className="rounded-2xl border border-slate-800 bg-[#121722] p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Activity className="w-4 h-4 text-emerald-400" />
              <h3 className="text-sm font-semibold text-white">模型额度实时监控</h3>
              <span className="rounded-full bg-slate-800 px-2 py-0.5 text-[10px] text-slate-300">
                每 5 分钟自动刷新
              </span>
            </div>
            <div className="flex items-center gap-2.5 text-[11px] text-slate-400">
              {quotas?.updated_at && (
                <span>
                  更新于 {new Date(quotas.updated_at * 1000).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit' })}
                </span>
              )}
              <button
                type="button"
                disabled={refreshingQuotas}
                onClick={handleRefreshQuotas}
                className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800/70 hover:bg-slate-800 px-2.5 py-1 text-[11px] font-medium text-slate-200 cursor-pointer disabled:opacity-50"
              >
                <RefreshCw className={`w-3 h-3 ${refreshingQuotas ? 'animate-spin' : ''}`} />
                <span>{refreshingQuotas ? '刷新中…' : '立即刷新'}</span>
              </button>
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            {(quotas?.cards || []).map((card) => (
              <div
                key={card.id}
                className="rounded-xl border border-slate-800/90 bg-[#0b0e14] p-3.5 space-y-2.5"
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="text-xs font-semibold text-slate-100 truncate">{card.title}</div>
                    <div className="text-[11px] text-slate-500 truncate">{card.subtitle}</div>
                  </div>
                  <span
                    className={`shrink-0 rounded-full px-2 py-0.5 text-[10px] font-medium border ${
                      card.status === 'ok'
                        ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-300'
                        : card.status === 'unlinked'
                        ? 'border-slate-700 bg-slate-800 text-slate-400'
                        : 'border-amber-500/35 bg-amber-500/15 text-amber-200'
                    }`}
                  >
                    {card.status === 'ok' ? '正常' : card.status === 'unlinked' ? '待授权' : card.status}
                  </span>
                </div>

                {card.error ? (
                  <div className="text-[11px] text-rose-300">{card.error}</div>
                ) : (
                  <div className="space-y-2">
                    {card.buckets.map((b) => (
                      <div key={b.id} className="space-y-1">
                        <div className="flex items-center justify-between text-[11px]">
                          <span className="text-slate-300">{b.label}</span>
                          <div className="flex items-center gap-2">
                            {b.reset_at && (
                              <span className="text-[10px] text-slate-500">{fmtReset(b.reset_at)}</span>
                            )}
                            {b.remaining_pct != null ? (
                              <span className={`font-bold tabular-nums ${pctTextColor(b.remaining_pct)}`}>
                                {b.remaining_pct.toFixed(b.remaining_pct % 1 === 0 ? 0 : 1)}%
                              </span>
                            ) : (
                              <span className="text-[11px] text-slate-300 truncate max-w-[180px]">{b.detail}</span>
                            )}
                          </div>
                        </div>
                        {b.remaining_pct != null && (
                          <div className="h-1.5 w-full rounded-full bg-slate-800 overflow-hidden">
                            <div
                              className={`h-full rounded-full transition-all ${pctBarColor(b.remaining_pct)}`}
                              style={{ width: `${Math.max(2, Math.min(100, b.remaining_pct))}%` }}
                            />
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            ))}
            {(!quotas || quotas.cards.length === 0) && (
              <div className="col-span-full py-6 text-center text-xs text-slate-500">
                正在采集 Google Antigravity、Google AI Ultra (Hermes) 与 OpenAI Codex 额度…
              </div>
            )}
          </div>
        </section>

        {/* Hermes Agent (Google AI Ultra · Gemini 4 Neon) Dual-Track Panel */}
        <section className="rounded-2xl border border-indigo-500/30 bg-gradient-to-br from-[#131828] to-[#111521] p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Sparkles className="w-4 h-4 text-indigo-400" />
              <h3 className="text-sm font-semibold text-white">Hermes Agent × Google AI Ultra（双轨试运行）</h3>
              {hermes?.version && (
                <span className="rounded bg-indigo-500/15 border border-indigo-500/30 px-1.5 py-0.5 text-[10px] font-mono text-indigo-200">
                  v{hermes.version}
                </span>
              )}
            </div>
            <div className="flex items-center gap-1.5 text-xs">
              <button
                type="button"
                disabled={hermesBusy || hermes?.master_provider === 'agy'}
                onClick={() => handleSwitchMasterBrain('agy')}
                className={`rounded-lg px-2.5 py-1 text-[11px] font-medium border transition cursor-pointer ${
                  hermes?.master_provider !== 'hermes'
                    ? 'border-emerald-500/40 bg-emerald-500/20 text-emerald-200'
                    : 'border-slate-700 bg-slate-800/70 text-slate-300 hover:bg-slate-800'
                }`}
              >
                Agy 原生（热备）
              </button>
              <button
                type="button"
                disabled={hermesBusy || !hermes?.authenticated || hermes?.master_provider === 'hermes'}
                onClick={() => handleSwitchMasterBrain('hermes', hermes?.master_provider === 'hermes' ? hermes.master_model : 'gemini-4-neon')}
                className={`rounded-lg px-2.5 py-1 text-[11px] font-medium border transition cursor-pointer disabled:opacity-45 ${
                  hermes?.master_provider === 'hermes'
                    ? 'border-indigo-400 bg-indigo-500 text-white'
                    : 'border-indigo-500/40 bg-indigo-500/15 text-indigo-200 hover:bg-indigo-500/25'
                }`}
                title={!hermes?.authenticated ? '请先完成下方 Google AI Ultra 授权' : '切换 Agora 主大脑至 Hermes Agent'}
              >
                Hermes
              </button>
              {hermes?.authenticated && hermes?.master_provider === 'hermes' && (
                <select
                  aria-label="Hermes 模型选择"
                  disabled={hermesBusy}
                  value={hermes.master_model || 'gemini-4-neon'}
                  onChange={(e) => handleSwitchMasterBrain('hermes', e.target.value)}
                  className="rounded-lg border border-indigo-500/40 bg-[#0b0e14] px-2 py-1 text-[11px] font-mono text-indigo-200 outline-none focus:border-indigo-400 cursor-pointer disabled:opacity-50"
                >
                  {(hermes.available_models?.length
                    ? hermes.available_models
                    : ['gemini-4-neon', 'gemini-4-hydrogen', 'gemini-4-carbon', 'gemini-3.5-flash-lite']
                  ).map((m) => (
                    <option key={m} value={m}>
                      {m === 'gemini-4-neon' ? `${m} (默认)` : m}
                    </option>
                  ))}
                </select>
              )}
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl bg-[#0b0e14]/90 border border-slate-800 px-3.5 py-2.5 text-xs">
            <div className="space-y-0.5">
              <div className="text-slate-200">
                授权状态：
                {hermes?.authenticated ? (
                  <span className="text-emerald-300 font-semibold">
                    已绑定 {hermes.email || 'Google AI Ultra'} {hermes.grant_remaining ? `(${hermes.grant_remaining})` : ''}
                  </span>
                ) : (
                  <span className="text-amber-300 font-semibold">尚未绑定 Google AI Ultra 账号</span>
                )}
              </div>
              <div className="text-[11px] text-slate-400">
                当前 Agora 总管引擎：<span className="font-mono text-indigo-300">{hermes?.master_provider || 'agy'}</span> /{' '}
                <span className="font-mono text-slate-300">{hermes?.master_model || 'gemini-4-neon'}</span>
                {' · '}默认使用 <span className="text-emerald-300">gemini-4-neon</span>，可按任务复杂度自主判断切档（含 Hydrogen / Carbon / Flash-Lite），双轨会话互不覆盖。
              </div>
            </div>

            <button
              type="button"
              disabled={hermesBusy}
              onClick={handleStartHermesAuth}
              className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-500 hover:bg-indigo-400 px-3 py-1.5 text-xs font-semibold text-white cursor-pointer disabled:opacity-50"
            >
              <KeyRound className="w-3.5 h-3.5" />
              <span>{hermes?.authenticated ? '重新授权 Ultra' : '发起 Google AI Ultra 授权'}</span>
            </button>
          </div>

          {hermesAuthUrl && (
            <div className="rounded-xl border border-indigo-500/40 bg-indigo-950/25 p-3.5 space-y-2.5 text-xs">
              <div className="font-medium text-indigo-200">
                步骤 1：点开下方链接登录你的 Google AI Ultra 账号（手机 / Mac 浏览器均可）：
              </div>
              <a
                href={hermesAuthUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-500 hover:bg-indigo-400 px-3 py-1.5 text-xs font-semibold text-white"
              >
                <ExternalLink className="w-3.5 h-3.5" />
                打开 Google AI Ultra OAuth 登录页
              </a>
              <div className="font-medium text-indigo-200 pt-1">
                步骤 2：授权后浏览器会跳到一个打不开的 <code className="text-amber-200">http://127.0.0.1:...</code> 页面（正常现象），直接复制地址栏完整网址粘贴到这里：
              </div>
              <div className="flex gap-2">
                <input
                  type="text"
                  value={hermesCallbackInput}
                  onChange={(e) => setHermesCallbackInput(e.target.value)}
                  placeholder="粘贴 http://127.0.0.1:.../oauth2callback?code=...&state=..."
                  className="flex-1 rounded-lg border border-slate-700 bg-[#0b0e14] px-3 py-1.5 text-xs text-slate-100 outline-none focus:border-indigo-400"
                />
                <button
                  type="button"
                  disabled={hermesBusy || !hermesCallbackInput.trim()}
                  onClick={handleCompleteHermesAuth}
                  className="shrink-0 rounded-lg bg-emerald-500 hover:bg-emerald-400 px-3.5 py-1.5 text-xs font-semibold text-slate-950 cursor-pointer disabled:opacity-50"
                >
                  {hermesBusy ? '绑定中…' : '完成绑定'}
                </button>
              </div>
            </div>
          )}

          {hermesMsg && <div className="text-xs text-indigo-200">{hermesMsg}</div>}
        </section>

        {/* Runtime Mode + Host Stats */}
        <section className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <div className="rounded-2xl border border-slate-800 bg-[#121722] p-4 flex flex-col justify-between">
            <div>
              <div className="flex items-center justify-between mb-3">
                <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
                  <Cpu className="w-4 h-4 text-indigo-400" />
                  运行时引擎模式
                </div>
                <div className="flex rounded-lg border border-slate-800 bg-[#0b0e14] p-0.5 text-xs">
                  <button
                    type="button"
                    onClick={() => handleSwitchMode('sandbox')}
                    className={`rounded-md px-2.5 py-1 font-medium cursor-pointer ${
                      systemState?.runtime_mode === 'sandbox'
                        ? 'bg-indigo-500 text-white'
                        : 'text-slate-400 hover:text-slate-200'
                    }`}
                  >
                    Sandbox 演练
                  </button>
                  <button
                    type="button"
                    onClick={() => handleSwitchMode('live')}
                    className={`rounded-md px-2.5 py-1 font-medium cursor-pointer ${
                      systemState?.runtime_mode === 'live'
                        ? 'bg-emerald-500 text-slate-950'
                        : 'text-slate-400 hover:text-slate-200'
                    }`}
                  >
                    Live 实机
                  </button>
                </div>
              </div>
              <p className="text-xs text-slate-400 leading-relaxed">
                {systemState?.runtime_mode === 'sandbox'
                  ? '沙箱使用模拟回复演练协作流程。切换到 Live 后，任务会交给真实员工运行。'
                  : 'Live 实机模式：直接驱动宿主机与容器内持久化 Agy ACP & Codex App-Server。'}
              </p>
              <div className="mt-3 rounded-xl bg-[#0b0e14] border border-slate-800/80 px-3 py-2 text-xs text-slate-300 font-mono whitespace-pre-wrap">
                {systemState?.host_stats?.gpu?.summary || 'GPU 状态查询中…'}
              </div>
            </div>

            <div className="mt-3 pt-2.5 border-t border-slate-800/80 flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  onClick={handleImportLegacy}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800/70 hover:bg-slate-800 px-2.5 py-1.5 text-[11px] font-medium text-slate-200 cursor-pointer"
                >
                  <Download className="w-3.5 h-3.5 text-indigo-400" />
                  导入历史会话
                </button>
                <button
                  type="button"
                  disabled={checkingWd}
                  onClick={async () => {
                    setCheckingWd(true)
                    try {
                      setWatchdog(await api.runWatchdog())
                    } finally {
                      setCheckingWd(false)
                    }
                  }}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-emerald-500/35 bg-emerald-500/10 hover:bg-emerald-500/20 px-2.5 py-1.5 text-[11px] font-medium text-emerald-200 cursor-pointer disabled:opacity-50"
                >
                  <Shield className="w-3.5 h-3.5" />
                  {checkingWd ? '体检中…' : '健康守卫体检'}
                </button>
              </div>
              {importMsg && <span className="text-[11px] text-emerald-300 truncate">{importMsg}</span>}
              {watchdog?.checks?.length > 0 && (
                <div className="w-full flex flex-wrap gap-1.5 pt-1">
                  {watchdog.checks.map((c: any) => (
                    <span
                      key={c.agent_id}
                      className={`rounded-md px-2 py-0.5 text-[10px] border ${
                        c.health === 'ok'
                          ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-300'
                          : 'border-amber-500/35 bg-amber-500/15 text-amber-200'
                      }`}
                      title={c.reason}
                    >
                      {c.name}: {c.health}
                    </span>
                  ))}
                </div>
              )}
            </div>
          </div>

          <div className="rounded-2xl border border-slate-800 bg-[#121722] p-4">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-100 mb-3">
              <Server className="w-4 h-4 text-sky-400" />
              宿主机 Docker 工作站
            </div>
            <div className="space-y-1.5 max-h-48 overflow-y-auto">
              {(systemState?.host_stats?.containers || []).map((c) => (
                <div
                  key={c.name}
                  className="flex items-center justify-between rounded-lg bg-[#0b0e14] border border-slate-800/70 px-3 py-1.5 text-xs"
                >
                  <span className="font-mono text-slate-200">{c.name}</span>
                  <span className="text-emerald-400">{c.status}</span>
                </div>
              ))}
              {(!systemState?.host_stats?.containers || systemState.host_stats.containers.length === 0) && (
                <div className="text-xs text-slate-500">暂无容器状态数据</div>
              )}
            </div>
          </div>
        </section>

        {/* Specialist Roster */}
        <section>
          <h3 className="text-sm font-semibold text-slate-200 mb-3">专家团队 ({agents.length})</h3>
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3.5">
            {agents.map((a) => (
              <div
                key={a.id}
                role="group" aria-label={a.name}
                className="rounded-2xl border border-slate-800 bg-[#121722] p-4 flex flex-col justify-between gap-3"
              >
                <div>
                  <div className="flex items-start justify-between gap-2">
                    <div className="flex items-center gap-2.5 min-w-0">
                      <PreviewableAgentAvatar agent={a} className="h-9 w-9 rounded-xl text-xs" />
                      <AgentIdentity agent={a} />
                    </div>
                    <AgentStatusBadge agent={a} />
                  </div>

                  <div className="mt-3 space-y-1 text-[11px] text-slate-400 font-mono">
                    {a.role_title && <div className="truncate font-sans" title={a.role_title}>{a.role_title}</div>}
                    <div>
                      provider: <span className="text-slate-200">{a.provider}</span>{' '}
                      {a.model && <span className="text-slate-500">({a.model})</span>}
                    </div>
                    <div className="truncate">
                      env:{' '}
                      <span className="text-slate-300">
                        {a.provider === 'remote_worker' ? '远程节点' : (
                          <>{a.runtime_mode === 'docker' ? `docker:${a.container_name}` : 'host'} · {a.cwd}</>
                        )}
                      </span>
                    </div>
                  </div>
                </div>

                <DecisionAuthorityFields value={a} supervisors={agents.filter((other) => other.id !== a.id)}
                  onChange={async (change) => onAgentSaved(await api.updateAgent(a.id, change))} />

                <div className="flex items-center gap-1.5 pt-2 border-t border-slate-800/80">
                  <button type="button"
                    onClick={() => {
                      setAvatar({ url: a.avatar_url || '', description: a.avatar_description || '', file: null })
                      setEditingAgent(a)
                    }}
                    className="rounded-lg border border-slate-700 px-2 py-1.5 text-xs text-slate-200 hover:bg-slate-800">
                    管理头像
                  </button>
                  <button
                    type="button"
                    onClick={() => onOpenDm(a.id)}
                    className="flex-1 rounded-lg border border-slate-700/80 bg-slate-800/60 hover:bg-slate-800 py-1.5 text-xs font-medium text-slate-200 transition cursor-pointer"
                  >
                    1v1 私聊
                  </button>
                  <button
                    type="button"
                    onClick={() => setMemoryAgent(a)}
                    className="inline-flex items-center gap-1 rounded-lg border border-indigo-500/30 bg-indigo-500/10 hover:bg-indigo-500/20 px-2.5 py-1.5 text-xs font-medium text-indigo-200 transition cursor-pointer"
                    title="查看与编辑项目总纲、公司与个人记忆"
                  >
                    <BookOpen className="w-3.5 h-3.5" />
                    记忆
                  </button>
                  {a.status === 'working' && (
                    <button
                      type="button"
                      onClick={() => api.interruptAgent(a.id)}
                      className="inline-flex items-center gap-1 rounded-lg border border-rose-500/40 bg-rose-500/15 hover:bg-rose-500/25 px-2.5 py-1.5 text-xs text-rose-200 cursor-pointer"
                    >
                      <Square className="w-3 h-3 fill-current" />
                    </button>
                  )}
                </div>
              </div>
            ))}
          </div>
        </section>

        {/* Team Rhythms (Daily 1:1 & Meta-Review) */}
        <section className="rounded-2xl border border-slate-800 bg-[#121722] p-4">
          <div className="flex items-center gap-2 text-sm font-semibold text-slate-100 mb-1">
            <CalendarClock className="w-4 h-4 text-violet-400" />
            团队节律引擎（定期 1:1 同步与系统复盘）
          </div>
          <p className="text-xs text-slate-400 mb-3">
            让专家们在静音频道自己开 1:1 对齐接口与进度，以及让 Agora 周期复盘并主动给你提改进点子。
          </p>

          <div className="space-y-2">
            {rhythms.map((r) => (
              <div
                key={r.id}
                className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-slate-800/90 bg-[#0b0e14] px-3.5 py-2.5"
              >
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <span className="text-xs font-semibold text-slate-100">{r.name}</span>
                    <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-400">
                      {r.schedule_type === 'daily'
                        ? `每日 ${r.daily_time_cst} CST`
                        : `每 ${r.interval_minutes} 分钟`}
                    </span>
                  </div>
                  <div className="text-[11px] text-slate-500 mt-0.5">
                    参与专家：{r.participants.map((p) => {
                      const ag = agents.find((a) => a.id === p)
                      return `@${ag ? agentDisplayName(ag.name, ag.id) : agentDisplayName(p)}`
                    }).join(' · ')}
                  </div>
                </div>

                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => handleToggleRhythm(r)}
                    className={`rounded-lg border px-2.5 py-1 text-[11px] font-medium cursor-pointer transition ${
                      r.enabled
                        ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-300'
                        : 'border-slate-700 bg-slate-800/60 text-slate-400 hover:text-slate-200'
                    }`}
                  >
                    {r.enabled ? '已开启' : '已暂停'}
                  </button>
                  <button
                    type="button"
                    disabled={runningRhythmId === r.id}
                    onClick={() => handleRunRhythm(r)}
                    className="inline-flex items-center gap-1 rounded-lg bg-violet-500/20 border border-violet-500/35 hover:bg-violet-500/30 disabled:opacity-50 px-2.5 py-1 text-[11px] font-medium text-violet-200 cursor-pointer"
                  >
                    <Play className="w-3 h-3" />
                    {runningRhythmId === r.id ? '触发中…' : '立即试跑'}
                  </button>
                </div>
              </div>
            ))}
            {rhythms.length === 0 && (
              <div className="text-xs text-slate-500">暂无配置的团队节律任务</div>
            )}
          </div>
        </section>

        {/* Private ntfy Offline Push Console */}
        <section className="rounded-2xl border border-slate-800 bg-[#121722] p-4">
          <div className="flex flex-wrap items-center justify-between gap-2 mb-1">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
              <Bell className="w-4 h-4 text-amber-400" />
              私有离线推送（ntfy）
            </div>
            {notifCfg && (
              <span
                className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
                  notifCfg.server_reachable
                    ? 'bg-emerald-500/15 text-emerald-300 border border-emerald-500/30'
                    : 'bg-rose-500/15 text-rose-300 border border-rose-500/30'
                }`}
              >
                {notifCfg.server_reachable ? 'ntfy 服务在线' : 'ntfy 未连通'}
              </span>
            )}
          </div>
          <p className="text-xs text-slate-400 mb-3">
            Z Fold7 安装开源 <span className="text-slate-200 font-medium">ntfy</span> App，订阅下方私有地址并开启“即时送达”即可熄屏秒收强提醒，点通知直跳对应话题。
          </p>

          {notifCfg && (
            <div className="space-y-3">
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5 rounded-xl border border-slate-800 bg-[#0b0e14] p-3 text-xs">
                <div>
                  <div className="text-[10px] text-slate-500 uppercase">ntfy 服务器地址</div>
                  <div className="font-mono text-indigo-300 break-all mt-0.5">{notifCfg.public_ntfy_url}</div>
                </div>
                <div>
                  <div className="text-[10px] text-slate-500 uppercase">订阅主题 (Topic)</div>
                  <div className="font-mono text-slate-200 mt-0.5">{notifCfg.topic}</div>
                </div>
                <div className="sm:col-span-2 pt-2 border-t border-slate-800/80 flex flex-wrap items-center gap-2">
                  <div className="text-[10px] text-slate-500 uppercase shrink-0">Access Token</div>
                  <code className="font-mono text-slate-200 bg-slate-900 px-2 py-0.5 rounded text-[11px] flex-1 min-w-[160px] truncate">
                    {notifCfg.token
                      ? showToken
                        ? notifCfg.token
                        : '••••••••••••••••••••••••••••'
                      : '未配置'}
                  </code>
                  <button
                    type="button"
                    onClick={() => setShowToken((v) => !v)}
                    className="p-1.5 rounded-lg border border-slate-800 text-slate-400 hover:text-white cursor-pointer"
                    title={showToken ? '隐藏' : '显示'}
                  >
                    {showToken ? <EyeOff className="w-3.5 h-3.5" /> : <Eye className="w-3.5 h-3.5" />}
                  </button>
                  {notifCfg.token && (
                    <button
                      type="button"
                      onClick={() => {
                        navigator.clipboard?.writeText(notifCfg.token)
                        setCopiedToken(true)
                        setTimeout(() => setCopiedToken(false), 1800)
                      }}
                      className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800 px-2.5 py-1 text-[11px] text-slate-200 hover:bg-slate-700 cursor-pointer"
                    >
                      {copiedToken ? <Check className="w-3 h-3 text-emerald-400" /> : <Copy className="w-3 h-3" />}
                      {copiedToken ? '已复制' : '复制 Token'}
                    </button>
                  )}
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-3 text-xs text-slate-300">
                <label className="inline-flex items-center gap-1.5 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={notifCfg.enabled}
                    onChange={(e) => handleUpdateNotif({ enabled: e.target.checked })}
                  />
                  启用离线推送
                </label>
                <label className="inline-flex items-center gap-1.5 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={notifCfg.notify_on_decision}
                    onChange={(e) => handleUpdateNotif({ notify_on_decision: e.target.checked })}
                  />
                  待拍板卡片
                </label>
                <label className="inline-flex items-center gap-1.5 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={notifCfg.notify_on_urgent_dm}
                    onChange={(e) => handleUpdateNotif({ notify_on_urgent_dm: e.target.checked })}
                  />
                  员工紧急 DM
                </label>
                <label className="inline-flex items-center gap-1.5 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={notifCfg.notify_on_error}
                    onChange={(e) => handleUpdateNotif({ notify_on_error: e.target.checked })}
                  />
                  系统异常告警
                </label>

                <button
                  type="button"
                  disabled={testingPush}
                  onClick={handleTestPush}
                  className="ml-auto inline-flex items-center gap-1.5 rounded-xl bg-amber-500 hover:bg-amber-400 disabled:opacity-50 px-3 py-1.5 text-xs font-semibold text-slate-950 cursor-pointer"
                >
                  <Send className="w-3.5 h-3.5" />
                  {testingPush ? '发送中…' : '发一条测试推送'}
                </button>
              </div>

              {pushResult && (
                <div className="text-xs text-indigo-300 bg-indigo-500/10 border border-indigo-500/25 rounded-lg px-3 py-1.5">
                  {pushResult}
                </div>
              )}

              {notifLogs.length > 0 && (
                <div className="space-y-1 max-h-32 overflow-y-auto pt-1">
                  {notifLogs.slice(0, 6).map((l) => (
                    <div
                      key={l.id}
                      className="flex items-center justify-between text-[11px] rounded-lg bg-[#0b0e14] border border-slate-800/60 px-2.5 py-1.5"
                    >
                      <span className="truncate text-slate-300">
                        <span className={l.ok ? 'text-emerald-400 mr-1.5' : 'text-rose-400 mr-1.5'}>
                          {l.ok ? '●' : '✕'}
                        </span>
                        {l.title}
                      </span>
                      <span className="text-slate-500 shrink-0 ml-2">{l.event_type}</span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </section>

        {/* Native Client Downloads (Android APK + Mac App) */}
        <section className="rounded-2xl border border-indigo-500/30 bg-gradient-to-br from-[#131928] to-[#111520] p-4">
          <div className="flex flex-wrap items-center justify-between gap-2 mb-2">
            <div className="flex items-center gap-2 text-sm font-semibold text-white">
              <Smartphone className="w-4 h-4 text-indigo-400" />
              客户端下载中心（Z Fold7 原生 APK + Mac 桌面端）
            </div>
            {releaseInfo?.android?.available && (
              <span className="rounded-full bg-indigo-500/20 border border-indigo-500/35 px-2.5 py-0.5 text-[11px] font-medium text-indigo-200">
                Android {releaseInfo.android.version || 'v1.0.0'}
              </span>
            )}
          </div>
          <p className="text-xs text-slate-400 mb-3">
            Android 原生 APK 已内置 Agora IPv6 根证书（免手动装证书）、折叠屏无缝切换、以及后台常驻 WebSocket 熄屏推送服务（无需再装 ntfy App）。
          </p>
          <div className="flex flex-wrap items-center gap-2.5">
            {releaseInfo?.android?.available ? (
              window.AgoraNative?.installApk ? (
                <button
                  type="button"
                  onClick={() => {
                    const base = transport.getActiveBaseForRequest(releaseInfo.android.download_url) || window.location.origin
                    window.AgoraNative?.installApk?.(`${base}${releaseInfo.android.download_url}`, transport.getSessionToken())
                  }}
                  className="inline-flex items-center gap-2 rounded-xl bg-indigo-500 hover:bg-indigo-400 px-4 py-2 text-xs font-semibold text-white shadow-lg shadow-indigo-500/20 transition cursor-pointer"
                >
                  <Download className="w-4 h-4" />
                  一键升级 {releaseInfo.android.filename} ({(releaseInfo.android.size / 1024 / 1024).toFixed(1)} MB)
                </button>
              ) : (
                <a
                  href={releaseInfo.android.download_url}
                  download={releaseInfo.android.filename}
                  className="inline-flex items-center gap-2 rounded-xl bg-indigo-500 hover:bg-indigo-400 px-4 py-2 text-xs font-semibold text-white shadow-lg shadow-indigo-500/20 transition"
                >
                  <Download className="w-4 h-4" />
                  下载 {releaseInfo.android.filename} ({(releaseInfo.android.size / 1024 / 1024).toFixed(1)} MB)
                </a>
              )
            ) : (
              <span className="text-xs text-slate-500">Android APK 正在构建发布中…</span>
            )}
            <div className="text-[11px] text-slate-400">
              Mac 端：Safari「文件 → 添加到程序坞」或 Chrome「安装 Agora」即可秒变独立 `.app`；原生 Tauri 源码位于 <code className="text-slate-300">desktop-mac/</code>
            </div>
          </div>
        </section>

        {/* Dual-Link Smart Network (IPv6 Priority -> Tailscale Fallback) */}
        <section className="rounded-2xl border border-slate-800 bg-[#121722] p-4">
          <div className="flex flex-wrap items-center justify-between gap-2 mb-1">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
              {net.activeLink === 'ipv6' ? (
                <Zap className="w-4 h-4 text-emerald-400" />
              ) : (
                <Globe className="w-4 h-4 text-sky-400" />
              )}
              双链路智能优选（优先公网 IPv6 · 自动兜底 Tailscale）
            </div>
            <div className="flex items-center gap-2">
              <span
                className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium border ${
                  net.activeLink === 'ipv6'
                    ? 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30'
                    : 'bg-sky-500/15 text-sky-300 border-sky-500/30'
                }`}
              >
                {net.activeLink === 'ipv6'
                  ? `⚡ IPv6 直连${net.ipv6RttMs ? ` (${net.ipv6RttMs}ms)` : ''}`
                  : net.activeLink === 'local'
                  ? '本地直连'
                  : '🌐 Tailscale 兜底'}
              </span>
              <button
                type="button"
                disabled={net.probing}
                onClick={() => transport.probeBestEndpoint()}
                className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800/70 hover:bg-slate-800 px-2.5 py-1 text-[11px] text-slate-200 cursor-pointer"
              >
                <RefreshCw className={`w-3 h-3 ${net.probing ? 'animate-spin' : ''}`} />
                测速切换
              </button>
            </div>
          </div>

          <p className="text-xs text-slate-400 mb-3">
            宿主机每 5 分钟自动检测公网 IPv6 前缀变化并自动用同一枚根证书续签；在 5G/家宽下优先走低延迟 IPv6，切到纯 IPv4 Wi-Fi 时自动无感切回 Tailscale。
          </p>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5 rounded-xl border border-slate-800 bg-[#0b0e14] p-3 text-xs mb-3">
            <div>
              <div className="text-[10px] text-emerald-400/90 uppercase font-medium">优先链路 · 公网 IPv6 直连</div>
              <div className="font-mono text-slate-200 break-all mt-0.5">{net.ipv6Url || '未检测到 IPv6'}</div>
              {net.ntfyIpv6Url && (
                <div className="text-[10px] text-slate-500 font-mono mt-1 break-all">
                  ntfy IPv6: {net.ntfyIpv6Url}
                </div>
              )}
            </div>
            <div>
              <div className="text-[10px] text-sky-400/90 uppercase font-medium">兜底链路 · Tailscale Funnel</div>
              <div className="font-mono text-slate-200 break-all mt-0.5">{net.tailscaleUrl}</div>
              <div className="text-[10px] text-slate-500 font-mono mt-1 break-all">
                ntfy Tailscale: {net.ntfyTailscaleUrl}
              </div>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2 text-xs">
            <div className="flex rounded-lg border border-slate-800 bg-[#0b0e14] p-0.5">
              <button
                type="button"
                onClick={() => transport.setMode('auto')}
                className={`rounded-md px-2.5 py-1 text-[11px] font-medium cursor-pointer ${
                  net.mode === 'auto' ? 'bg-emerald-500 text-slate-950' : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                自动优先 IPv6
              </button>
              <button
                type="button"
                onClick={() => transport.setMode('tailscale')}
                className={`rounded-md px-2.5 py-1 text-[11px] font-medium cursor-pointer ${
                  net.mode === 'tailscale' ? 'bg-sky-500 text-slate-950' : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                仅 Tailscale
              </button>
            </div>

            {net.hasCaCert && (
              <a
                href="/api/system/ipv6-ca.crt"
                download="agora-root-ca.crt"
                className="inline-flex items-center gap-1.5 rounded-lg border border-emerald-500/35 bg-emerald-500/10 hover:bg-emerald-500/20 px-3 py-1.5 text-[11px] font-medium text-emerald-200"
              >
                <Download className="w-3.5 h-3.5" />
                下载 IPv6 根证书 (.crt · 装一次永久有效)
              </a>
            )}

            {net.ipv6Error && (
              <span className="text-[11px] text-amber-300/90">{net.ipv6Error}</span>
            )}
          </div>
        </section>

        {/* Passkey Security */}
        <section className="rounded-2xl border border-slate-800 bg-[#121722] p-4">
          <div className="flex items-center gap-2 text-sm font-semibold text-slate-100 mb-1">
            <Shield className="w-4 h-4 text-emerald-400" />
            WebAuthn 通行密钥（Z Fold7 指纹 / Mac Touch ID）
          </div>
          <p className="text-xs text-slate-400 mb-3">
            在手机或 Mac 上绑定当前设备的生物识别密钥，下次打开公网入口一按秒进。
          </p>

          <div className="flex flex-wrap gap-2 mb-3">
            <input
              type="text"
              value={pkLabel}
              onChange={(e) => setPkLabel(e.target.value)}
              placeholder="设备备注（例如：Z Fold7 指纹 / MacBook Touch ID）"
              className="flex-1 min-w-[200px] rounded-xl border border-slate-800 bg-[#0b0e14] px-3 py-2 text-xs text-slate-100 outline-none focus:border-indigo-500/70"
            />
            <button
              type="button"
              onClick={handleRegisterPasskey}
              disabled={pkBusy}
              className="inline-flex items-center gap-1.5 rounded-xl bg-emerald-500 hover:bg-emerald-400 disabled:opacity-50 px-3.5 py-2 text-xs font-semibold text-slate-950 transition cursor-pointer"
            >
              <Fingerprint className="w-4 h-4" />
              {pkBusy ? '绑定中…' : '绑定当前设备'}
            </button>
          </div>

          <div className="space-y-1.5">
            {passkeys.map((pk) => (
              <div
                key={pk.id}
                className="flex items-center justify-between rounded-xl border border-slate-800/80 bg-[#0b0e14] px-3 py-2 text-xs"
              >
                <div className="flex items-center gap-2">
                  <Fingerprint className="w-3.5 h-3.5 text-emerald-400" />
                  <span className="text-slate-200 font-medium">{pk.label}</span>
                </div>
                <button
                  type="button"
                  onClick={() => handleDeletePasskey(pk.id)}
                  className="text-slate-500 hover:text-rose-400 p-1 cursor-pointer"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              </div>
            ))}
            {passkeys.length === 0 && (
              <div className="text-xs text-slate-500">尚未绑定设备 Passkey</div>
            )}
          </div>
        </section>
      </div>

      {/* Living Memory Editor Modal */}
      {memoryAgent && <MemoryModal agent={memoryAgent} onClose={() => setMemoryAgent(null)} />}

      {editingAgent && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-4" onClick={() => { if (!hireBusy) setEditingAgent(null) }}>
          <form role="dialog" aria-modal="true" aria-label="管理员工头像" onSubmit={saveProfile} onClick={(e) => e.stopPropagation()}
            className="max-h-[90dvh] w-full max-w-lg space-y-4 overflow-y-auto rounded-2xl border border-slate-800 bg-[#12161f] p-5">
            <h3 className="text-sm font-semibold text-white">{editingAgent.name} · 管理头像</h3>
            <AvatarFields draft={avatar} onChange={setAvatar} peers={agents.filter((a) => a.id !== editingAgent.id)} />
            <div className="flex justify-end gap-2 text-xs">
              <button type="button" disabled={hireBusy} onClick={() => setEditingAgent(null)} className="rounded-lg border border-slate-700 px-3 py-2">取消</button>
              <button type="submit" disabled={hireBusy} className="rounded-lg bg-indigo-500 px-3 py-2 font-medium text-white">{hireBusy ? '保存中…' : '保存'}</button>
            </div>
          </form>
        </div>
      )}

      {/* Hire Specialist Modal */}
      {showHire && (
        <div
          className="fixed inset-0 z-50 bg-black/75 backdrop-blur-sm flex items-center justify-center p-4"
          onClick={() => { if (!hireBusy) setShowHire(false) }}
        >
          <div
            role="dialog" aria-modal="true" aria-label="招新专家"
            className="max-h-[90dvh] overflow-y-auto w-full max-w-lg rounded-2xl border border-slate-800 bg-[#12161f] p-5 shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between mb-4">
              <div className="flex items-center gap-2 text-base font-semibold text-white">
                <Plus className="w-4 h-4 text-indigo-400" />
                10 秒招新专家（Specialist）
              </div>
              <button
                type="button"
                disabled={hireBusy} aria-label="关闭"
                onClick={() => setShowHire(false)}
                className="p-1 rounded-lg text-slate-400 hover:text-white cursor-pointer"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <form onSubmit={saveProfile} className="space-y-3">
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-xs text-slate-400 mb-1">专家名称 *</label>
                  <input
                    required
                    value={hireForm.name}
                    onChange={(e) => setHireForm((f) => ({ ...f, name: e.target.value }))}
                    maxLength={120}
                    placeholder="例如：Gemini_AIDND_青禾"
                    className="w-full rounded-xl border border-slate-800 bg-[#0b0e14] px-3 py-2 text-xs text-slate-100 outline-none focus:border-indigo-500"
                  />
                </div>
                <div>
                  <label className="block text-xs text-slate-400 mb-1">岗位头衔 *</label>
                  <input
                    required
                    value={hireForm.role_title}
                    onChange={(e) => setHireForm((f) => ({ ...f, role_title: e.target.value }))}
                    placeholder="例如：美术与多模态专家"
                    className="w-full rounded-xl border border-slate-800 bg-[#0b0e14] px-3 py-2 text-xs text-slate-100 outline-none focus:border-indigo-500"
                  />
                </div>
              </div>

              <p className="text-xs text-slate-400">名称按「模型_项目_自选名」填写，须全员唯一。Agora 与 GPT_Agora 为双核保留名，新名称不可包含 agora。</p>
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-xs text-slate-400 mb-1">引擎 Provider</label>
                  <select
                    value={hireForm.provider}
                    onChange={(e) => setHireForm((f) => ({ ...f, provider: e.target.value }))}
                    className="w-full rounded-xl border border-slate-800 bg-[#0b0e14] px-3 py-2 text-xs text-slate-100 outline-none"
                  >
                    <option value="agy">Antigravity (Gemini)</option>
                    <option value="codex">Codex (GPT)</option>
                  </select>
                </div>
                <div>
                  <label className="block text-xs text-slate-400 mb-1">工作目录</label>
                  <input
                    value={hireForm.cwd}
                    onChange={(e) => setHireForm((f) => ({ ...f, cwd: e.target.value }))}
                    className="w-full rounded-xl border border-slate-800 bg-[#0b0e14] px-3 py-2 text-xs text-slate-100 outline-none font-mono"
                  />
                </div>
              </div>

              <div>
                <label className="block text-xs text-slate-400 mb-1">职责与人格边界</label>
                <textarea
                  rows={3}
                  value={hireForm.persona}
                  onChange={(e) => setHireForm((f) => ({ ...f, persona: e.target.value }))}
                  placeholder="描述该专家负责的领域、产出标准、汇报风格…"
                  className="w-full rounded-xl border border-slate-800 bg-[#0b0e14] px-3 py-2 text-xs text-slate-100 outline-none focus:border-indigo-500"
                />
              </div>

              <DecisionAuthorityFields value={hireForm} supervisors={agents} disabled={hireBusy}
                onChange={(change) => setHireForm((form) => ({ ...form, ...change }))} />
              <AvatarFields draft={avatar} onChange={setAvatar} peers={agents} />
              <div className="flex items-center justify-between pt-2">
                <div className="flex items-center gap-1.5">
                  {AVATAR_COLORS.map((c) => (
                    <button
                      key={c}
                      type="button"
                      onClick={() => setHireForm((f) => ({ ...f, avatar_color: c }))}
                      className={`w-5 h-5 rounded-full cursor-pointer transition ${
                        hireForm.avatar_color === c ? 'ring-2 ring-white ring-offset-2 ring-offset-[#12161f]' : ''
                      }`}
                      style={{ backgroundColor: c }}
                    />
                  ))}
                </div>
                <button
                  type="submit"
                  disabled={hireBusy}
                  className="rounded-xl bg-indigo-500 hover:bg-indigo-400 disabled:opacity-50 px-4 py-2 text-xs font-semibold text-white cursor-pointer"
                >
                  {hireBusy ? '入职中…' : '立即上岗'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  )
}
