/**
 * 登录页面
 * 租户使用 API Key 交换短期 JWT；管理端使用独立 Admin Token。
 * 不保存原始 API Key，管理端 Token 仅保存在 sessionStorage。
 */

import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Cloud, KeyRound, Shield, ArrowRight, Eye, EyeOff } from 'lucide-react'
import { Button, Input, toast } from '../components/ui'
import {
  authApi, adminApi, setTenantToken, setAdminToken,
  clearTenantSession, clearAdminSession,
} from '../api/client'

export default function Login() {
  const navigate = useNavigate()
  const [mode, setMode] = useState('tenant') // tenant | admin
  const [key, setKey] = useState('')
  const [showKey, setShowKey] = useState(false)
  const [loading, setLoading] = useState(false)

  const handleModeSwitch = (newMode) => {
    if (loading || newMode === mode) return
    setMode(newMode)
    setKey('')
    setShowKey(false)
  }

  const handleLogin = async () => {
    const credential = key.trim()
    if (!credential) {
      toast(mode === 'tenant' ? '请输入 API Key' : '请输入管理端 Token', 'warning')
      return
    }
    if (loading) return

    setLoading(true)
    try {
      if (mode === 'tenant') {
        const data = await authApi.login(credential)
        if (!data.access_token) throw new Error('登录响应缺少 access_token')
        clearAdminSession()
        clearTenantSession()
        setTenantToken(data.access_token)
        toast(`登录成功，欢迎 ${data.tenant_name || '租户'}`, 'success')
        navigate('/dashboard', { replace: true })
      } else {
        await adminApi.verify(credential)
        clearTenantSession()
        setAdminToken(credential)
        toast('管理端登录成功', 'success')
        navigate('/admin', { replace: true })
      }
      setKey('')
    } catch (err) {
      if (mode === 'tenant') clearTenantSession()
      else clearAdminSession()
      toast(err.message || '登录失败，请检查凭证', 'error')
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="min-h-screen flex items-center justify-center bg-gradient-to-br from-slate-900 via-slate-950 to-slate-900 animated-gradient p-4">
      {/* 背景装饰 */}
      <div className="absolute inset-0 overflow-hidden pointer-events-none">
        <div className="absolute top-1/4 left-1/4 w-96 h-96 bg-brand-500/10 rounded-full blur-3xl" />
        <div className="absolute bottom-1/4 right-1/4 w-96 h-96 bg-indigo-500/10 rounded-full blur-3xl" />
      </div>

      <div className="relative w-full max-w-md">
        {/* Logo */}
        <div className="text-center mb-8">
          <div className="inline-flex items-center justify-center w-16 h-16 bg-white/5 backdrop-blur-md rounded-2xl mb-4 border border-slate-600/50">
            <Cloud className="w-8 h-8 text-white" />
          </div>
          <h1 className="text-2xl font-bold text-white">元熙智能云</h1>
          <p className="text-sm text-white/50 mt-1">GPU 托管平台</p>
        </div>

        {/* 登录卡片 */}
        <div className="bg-slate-800/95 backdrop-blur-xl rounded-2xl shadow-2xl p-8 border border-slate-600/50">
          {/* 模式切换 */}
          <div className="flex gap-2 p-1 bg-slate-700 rounded-xl mb-6">
            <button
              type="button"
              disabled={loading}
              onClick={() => handleModeSwitch('tenant')}
              className={`flex-1 flex items-center justify-center gap-2 py-2.5 rounded-lg text-sm font-medium transition-all disabled:opacity-60 ${mode === 'tenant' ? 'bg-slate-600 shadow-sm text-slate-100' : 'text-slate-500'}`}
            >
              <KeyRound className="w-4 h-4" />
              租户登录
            </button>
            <button
              type="button"
              disabled={loading}
              onClick={() => handleModeSwitch('admin')}
              className={`flex-1 flex items-center justify-center gap-2 py-2.5 rounded-lg text-sm font-medium transition-all disabled:opacity-60 ${mode === 'admin' ? 'bg-slate-600 shadow-sm text-slate-100' : 'text-slate-500'}`}
            >
              <Shield className="w-4 h-4" />
              管理端
            </button>
          </div>

          {/* 输入区 */}
          <div className="space-y-4">
            <div>
              <label className="block text-sm font-medium text-slate-300 mb-1.5">
                {mode === 'tenant' ? 'API Key' : 'Admin Token'}
              </label>
              <div className="relative">
                <Input
                  type={showKey ? 'text' : 'password'}
                  value={key}
                  autoComplete={mode === 'tenant' ? 'off' : 'current-password'}
                  onChange={(e) => setKey(e.target.value)}
                  placeholder={
                    mode === 'tenant'
                      ? '请输入 API Key（sk_ 开头）'
                      : '请输入管理端 Token'
                  }
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      e.preventDefault()
                      handleLogin()
                    }
                  }}
                  className="pr-10"
                />
                <button
                  type="button"
                  onClick={() => setShowKey(!showKey)}
                  className="absolute right-3 top-1/2 -translate-y-1/2 w-4 h-4 text-slate-500 hover:text-slate-300 transition-colors"
                  aria-label={showKey ? '隐藏凭证' : '显示凭证'}
                >
                  {showKey ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
                </button>
              </div>
              <p className="mt-2 text-xs text-slate-500">
                {mode === 'tenant'
                  ? 'API Key 仅用于换取短期登录凭证，不会保存在浏览器中；轮换 Key 后旧登录会失效'
                  : '管理端 Token 仅保存在当前标签页的会话存储中，关闭标签页后自动清除'}
              </p>
            </div>

            <Button
              onClick={handleLogin}
              loading={loading}
              className="w-full"
              size="lg"
            >
              登录
              <ArrowRight className="w-4 h-4" />
            </Button>
          </div>
        </div>

        <p className="text-center text-xs text-white/30 mt-6">
          元熙智能云 GPU 托管模式 · v1.0
        </p>
      </div>
    </div>
  )
}
