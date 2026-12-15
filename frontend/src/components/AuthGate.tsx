import { useState, type FormEvent } from 'react'
import { Fingerprint, Lock, ShieldCheck, ArrowRight, AlertCircle } from 'lucide-react'
import { api } from '../api'
import type { AuthStatus } from '../types'

interface Props {
  status: AuthStatus
  onAuthenticated: (next: AuthStatus) => void
}

export function AuthGate({ status, onAuthenticated }: Props) {
  const isSetup = !status.initialized
  const [username, setUsername] = useState(status.username || 'WinXP')
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  async function handleSubmit(e: FormEvent) {
    e.preventDefault()
    setError('')
    if (isSetup) {
      if (password.length < 10) {
        setError('主密码长度至少 10 位，确保公网访问安全。')
        return
      }
      if (password !== confirm) {
        setError('两次输入的密码不一致。')
        return
      }
    }
    setLoading(true)
    try {
      const next = isSetup
        ? await api.authSetup(username.trim() || 'WinXP', password)
        : await api.authLogin(password)
      onAuthenticated(next)
    } catch (err: any) {
      setError(err?.message || '认证失败')
    } finally {
      setLoading(false)
    }
  }

  async function handlePasskey() {
    setError('')
    setLoading(true)
    try {
      const next = await api.loginWithPasskey()
      onAuthenticated(next)
    } catch (err: any) {
      setError(err?.message || 'Passkey 验证失败')
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="min-h-full flex items-center justify-center p-4 bg-[radial-gradient(ellipse_at_top,_rgba(99,102,241,0.16),_transparent_55%)]">
      <div className="w-full max-w-md rounded-2xl border border-slate-800/90 bg-[#12161f]/95 p-7 shadow-2xl shadow-black/50 backdrop-blur">
        <div className="flex items-center gap-3.5 mb-6">
          <img src="/agora-icon.svg" alt="Agora" className="w-11 h-11 rounded-xl shadow-lg shadow-indigo-500/20" />
          <div>
            <h1 className="text-xl font-semibold tracking-tight text-white">Agora</h1>
            <p className="text-xs text-slate-400">AI Corporation Headquarters</p>
          </div>
        </div>

        <div className="mb-5">
          <h2 className="text-base font-medium text-slate-100">
            {isSetup ? '首次初始化 Master 主凭据' : `欢迎回来，${status.username || 'WinXP'}`}
          </h2>
          <p className="text-xs text-slate-400 mt-1">
            {isSetup
              ? '设置高强度主密码（≥10位）。登录后可在「运维台」一键绑定 Z Fold7 指纹 / Mac Touch ID 通行密钥。'
              : '已启用公网安全保护。请验证身份进入公司总部。'}
          </p>
        </div>

        {!isSetup && status.passkeys_count > 0 && (
          <button
            type="button"
            onClick={handlePasskey}
            disabled={loading}
            className="w-full mb-4 flex items-center justify-center gap-2.5 rounded-xl bg-indigo-500 hover:bg-indigo-400 disabled:opacity-50 px-4 py-3 text-sm font-medium text-white shadow-lg shadow-indigo-500/20 transition cursor-pointer"
          >
            <Fingerprint className="w-4 h-4" />
            <span>使用指纹 / Touch ID 登录</span>
          </button>
        )}

        <form onSubmit={handleSubmit} className="space-y-3.5">
          {isSetup && (
            <div>
              <label className="block text-xs font-medium text-slate-400 mb-1">Master 称呼</label>
              <input
                type="text"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                className="w-full rounded-xl border border-slate-800 bg-[#0b0e14] px-3.5 py-2.5 text-sm text-slate-100 outline-none focus:border-indigo-500/70 transition"
                placeholder="WinXP"
                required
              />
            </div>
          )}

          <div>
            <label className="block text-xs font-medium text-slate-400 mb-1">
              {isSetup ? '设置主密码（至少 10 位）' : '主密码'}
            </label>
            <div className="relative">
              <Lock className="w-4 h-4 text-slate-500 absolute left-3.5 top-3" />
              <input
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                className="w-full rounded-xl border border-slate-800 bg-[#0b0e14] pl-10 pr-3.5 py-2.5 text-sm text-slate-100 outline-none focus:border-indigo-500/70 transition"
                placeholder={isSetup ? '至少 10 位强密码' : '输入主密码'}
                autoFocus
                required
              />
            </div>
          </div>

          {isSetup && (
            <div>
              <label className="block text-xs font-medium text-slate-400 mb-1">确认主密码</label>
              <div className="relative">
                <ShieldCheck className="w-4 h-4 text-slate-500 absolute left-3.5 top-3" />
                <input
                  type="password"
                  value={confirm}
                  onChange={(e) => setConfirm(e.target.value)}
                  className="w-full rounded-xl border border-slate-800 bg-[#0b0e14] pl-10 pr-3.5 py-2.5 text-sm text-slate-100 outline-none focus:border-indigo-500/70 transition"
                  placeholder="再次输入密码"
                  required
                />
              </div>
            </div>
          )}

          {error && (
            <div className="flex items-start gap-2 rounded-xl border border-rose-500/30 bg-rose-500/10 px-3 py-2.5 text-xs text-rose-300">
              <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
              <span>{error}</span>
            </div>
          )}

          <button
            type="submit"
            disabled={loading}
            className="w-full flex items-center justify-center gap-2 rounded-xl bg-slate-100 hover:bg-white disabled:opacity-50 px-4 py-2.5 text-sm font-semibold text-slate-900 transition cursor-pointer"
          >
            <span>{loading ? '验证中…' : isSetup ? '初始化并进入 Agora' : '密码登录'}</span>
            <ArrowRight className="w-4 h-4" />
          </button>
        </form>
      </div>
    </div>
  )
}
