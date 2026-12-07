/**
 * 管理端页面
 * - 创建租户
 * - 租户列表
 * - GPU 资源概览
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { useNavigate, Navigate } from 'react-router-dom'
import {
  Shield, Users, Cpu, Plus, Copy, RefreshCw,
  Server, Activity, LogOut, Pencil, Search, Trash2, KeyRound,
  Eye, EyeOff
} from 'lucide-react'
import {
  Card, Button, Input, Select, StatusBadge, Modal,
  toast, PageLoader, EmptyState, Progress, copyText
} from '../components/ui'
import {
  adminApi, hasAdminSession, clearAdminSession,
} from '../api/client'

export default function AdminPage() {
  const navigate = useNavigate()
  const [tenants, setTenants] = useState([])
  const [gpuData, setGpuData] = useState(null)
  const [nodes, setNodes] = useState([])
  const [loading, setLoading] = useState(true)
  const [showCreate, setShowCreate] = useState(false)
  const [creating, setCreating] = useState(false)
  const [newTenantResult, setNewTenantResult] = useState(null)
  const [rotatedKey, setRotatedKey] = useState(null)
  const [busyTenantId, setBusyTenantId] = useState(null)
  const [removingNodeId, setRemovingNodeId] = useState(null)
  const mountedRef = useRef(true)
  const fetchingRef = useRef(false)
  const adminToken = hasAdminSession()

  // 创建表单
  const [form, setForm] = useState({
    name: '',
    gpu_memory_util: 0.4,
    max_model_len: 4096,
    storage_quota_gb: 50,
    qps_limit: 10,
    max_concurrent_services: 5,
    gpu_device_ids: '',
  })

  // 编辑配额
  const [editTenant, setEditTenant] = useState(null)
  const [editForm, setEditForm] = useState({
    gpu_memory_util: 0.4,
    max_model_len: 4096,
    storage_quota_gb: 50,
    qps_limit: 10,
    max_concurrent_services: 5,
    gpu_device_ids: '',
  })
  const [savingQuota, setSavingQuota] = useState(false)

  // 搜索关键词
  const [searchKeyword, setSearchKeyword] = useState('')
  const [showDeleted, setShowDeleted] = useState(false)

  const fetchData = useCallback(async () => {
    if (fetchingRef.current) return
    fetchingRef.current = true
    try {
      const [t, g, n] = await Promise.all([
        adminApi.listTenants(showDeleted),
        adminApi.getGpuOverview().catch(() => null),
        adminApi.listNodes().catch(() => ({ nodes: [] })),
      ])
      if (!mountedRef.current) return
      setTenants(t || [])
      setGpuData(g)
      setNodes(n.nodes || [])
    } catch (err) {
      if (mountedRef.current) toast(`获取数据失败: ${err.message}`, 'error')
    } finally {
      fetchingRef.current = false
      if (mountedRef.current) setLoading(false)
    }
  }, [showDeleted])

  useEffect(() => {
    mountedRef.current = true
    if (adminToken) fetchData()
    return () => {
      mountedRef.current = false
    }
  }, [adminToken, fetchData])

  if (!adminToken) {
    return <Navigate to="/login" replace />
  }

  // 搜索过滤
  const filteredTenants = tenants.filter(t => {
    if (!searchKeyword.trim()) return true
    const kw = searchKeyword.toLowerCase()
    return t.name.toLowerCase().includes(kw) || t.tenant_id.toLowerCase().includes(kw)
  })

  const handleCreate = async () => {
    if (creating) return
    if (!form.name.trim()) {
      toast('请输入租户名称', 'warning')
      return
    }

    setCreating(true)
    try {
      const resp = await adminApi.createTenant({
        ...form,
        gpu_memory_util: parseFloat(form.gpu_memory_util),
        max_model_len: parseInt(form.max_model_len),
        storage_quota_gb: parseInt(form.storage_quota_gb),
        qps_limit: parseInt(form.qps_limit),
        max_concurrent_services: parseInt(form.max_concurrent_services),
        gpu_device_ids: form.gpu_device_ids || null,
      })
      setNewTenantResult(resp)
      toast('租户创建成功', 'success')
      fetchData()
    } catch (err) {
      toast(`创建失败: ${err.message}`, 'error')
    } finally {
      setCreating(false)
    }
  }

  const handleCopy = (text, label) => {
    copyText(text)
      .then(() => toast(`${label} 已复制`, 'success'))
      .catch(() => toast('复制失败，请手动复制', 'error'))
  }

  const handleStatusChange = async (tenantId, newStatus) => {
    if (busyTenantId) return
    setBusyTenantId(tenantId)
    try {
      await adminApi.updateTenantStatus(tenantId, newStatus)
      toast('状态已更新', 'success')
      await fetchData()
    } catch (err) {
      toast(`操作失败: ${err.message}`, 'error')
    } finally {
      setBusyTenantId(null)
    }
  }

  const handleRotateKey = async (tenant) => {
    if (busyTenantId) return
    if (!window.confirm(
      `确认为租户 ${tenant.name} 轮换 API Key？\n旧 API Key 和该租户已签发的登录凭证将立即失效，新 Key 仅展示一次。`
    )) return

    setBusyTenantId(tenant.tenant_id)
    try {
      const resp = await adminApi.rotateTenantKey(tenant.tenant_id)
      setRotatedKey({
        tenant_id: resp.tenant_id,
        name: tenant.name,
        api_key: resp.api_key,
      })
    } catch (err) {
      toast(`轮换失败: ${err.message}`, 'error')
    } finally {
      setBusyTenantId(null)
    }
  }

  const handleEditQuota = (tenant) => {
    setEditTenant(tenant)
    setEditForm({
      gpu_memory_util: tenant.gpu_memory_util,
      max_model_len: tenant.max_model_len,
      storage_quota_gb: tenant.storage_quota_gb,
      qps_limit: tenant.qps_limit,
      max_concurrent_services: tenant.max_concurrent_services,
      gpu_device_ids: tenant.gpu_device_ids || '',
    })
  }

  const handleSaveQuota = async () => {
    if (savingQuota || !editTenant) return
    setSavingQuota(true)
    try {
      await adminApi.updateTenantQuota(editTenant.tenant_id, {
        gpu_memory_util: parseFloat(editForm.gpu_memory_util),
        max_model_len: parseInt(editForm.max_model_len),
        storage_quota_gb: parseInt(editForm.storage_quota_gb),
        qps_limit: parseInt(editForm.qps_limit),
        max_concurrent_services: parseInt(editForm.max_concurrent_services),
        gpu_device_ids: editForm.gpu_device_ids || null,
      })
      toast('资源配额已更新', 'success')
      setEditTenant(null)
      fetchData()
    } catch (err) {
      toast(`更新失败: ${err.message}`, 'error')
    } finally {
      setSavingQuota(false)
    }
  }

  const handleRemoveNode = async (node) => {
    if (removingNodeId) return
    if (!window.confirm(
      `确认移除节点 ${node.name}（${node.ip}）？\n移除后该节点不再参与调度；节点上仍存在的容器不会被自动处置。`
    )) return
    setRemovingNodeId(node.node_id)
    try {
      await adminApi.removeNode(node.node_id)
      toast('节点已移除', 'success')
      await fetchData()
    } catch (err) {
      toast(`移除失败: ${err.message}`, 'error')
    } finally {
      setRemovingNodeId(null)
    }
  }

  const resetCreateForm = () => {
    setForm({
      name: '', gpu_memory_util: 0.4, max_model_len: 4096,
      storage_quota_gb: 50, qps_limit: 10, max_concurrent_services: 5,
      gpu_device_ids: '',
    })
  }

  const closeCreateModal = () => {
    if (creating) return
    setShowCreate(false)
    setNewTenantResult(null)
  }

  const handleLogout = () => {
    clearAdminSession()
    navigate('/login', { replace: true })
  }

  if (loading) return <PageLoader />

  return (
    <div className="min-h-screen bg-slate-950">
      {/* 顶栏 */}
      <header className="bg-slate-950 text-white px-6 h-14 flex items-center justify-between">
        <div className="flex items-center gap-2.5">
          <div className="w-8 h-8 bg-brand-600 rounded-lg flex items-center justify-center">
            <Shield className="w-4.5 h-4.5 text-slate-900" style={{ width: 18, height: 18 }} />
          </div>
          <span className="font-semibold">GPU 托管平台 · 管理端</span>
        </div>
        <Button variant="ghost" size="sm" onClick={handleLogout} className="text-slate-500 hover:text-white hover:bg-slate-800">
          <LogOut className="w-4 h-4" /> 退出
        </Button>
      </header>

      <div className="p-6 max-w-6xl mx-auto space-y-6">
        {/* GPU 资源概览 */}
        {gpuData && (
          <Card className="p-6">
            <div className="flex items-center justify-between mb-5">
              <div className="flex items-center gap-2">
                <Cpu className="w-5 h-5 text-brand-300" />
                <h3 className="font-semibold text-slate-100">GPU 资源概览</h3>
              </div>
              <Button variant="outline" size="sm" onClick={fetchData}>
                <RefreshCw className="w-3.5 h-3.5" /> 刷新
              </Button>
            </div>

            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
              {gpuData.gpus?.map(gpu => (
                <div key={`${gpu.node ? gpu.node + '-' : ''}gpu-${gpu.gpu_id}`} className="p-4 bg-slate-700/50 rounded-xl">
                  <div className="flex items-center justify-between mb-3">
                    <div className="flex items-center gap-2">
                      <Server className="w-4 h-4 text-brand-300" />
                      <span className="text-sm font-medium text-slate-200">GPU {gpu.gpu_id}</span>
                      {gpu.node && <span className="text-xs text-slate-500">@ {gpu.node}</span>}
                    </div>
                    <span className="text-xs text-slate-500">{gpu.name}</span>
                  </div>
                  <div className="space-y-2">
                    <div className="flex items-center justify-between text-xs">
                      <span className="text-slate-400">显存使用</span>
                      <span className="text-slate-300">
                        {gpu.used_mb} / {gpu.total_mb} MB
                      </span>
                    </div>
                    <Progress
                      value={gpu.usage_percent}
                      color={gpu.usage_percent > 80 ? 'danger' : gpu.usage_percent > 60 ? 'warning' : 'success'}
                    />
                    <div className="flex justify-between text-xs text-slate-500">
                      <span>已用: {gpu.used_mb}MB</span>
                      <span>可用: {gpu.available_mb}MB</span>
                    </div>
                  </div>
                </div>
              ))}
            </div>
            {gpuData.total_gpus === 0 && (
              <p className="text-center text-slate-500 py-8">未检测到 GPU</p>
            )}
          </Card>
        )}

        {/* 节点管理（集群模式） */}
        {nodes.length > 0 && (
          <Card className="p-6">
            <div className="flex items-center justify-between mb-5">
              <div className="flex items-center gap-2">
                <Server className="w-5 h-5 text-brand-300" />
                <h3 className="font-semibold text-slate-100">计算节点</h3>
                <span className="text-sm text-slate-500">({nodes.length})</span>
              </div>
            </div>

            <div className="overflow-x-auto">
              <table className="w-full">
                <thead>
                  <tr className="border-b border-slate-700">
                    <th className="text-left py-3 px-2 text-xs font-medium text-slate-400">节点</th>
                    <th className="text-left py-3 px-2 text-xs font-medium text-slate-400">状态</th>
                    <th className="text-left py-3 px-2 text-xs font-medium text-slate-400">GPU</th>
                    <th className="text-left py-3 px-2 text-xs font-medium text-slate-400">可用显存</th>
                    <th className="text-left py-3 px-2 text-xs font-medium text-slate-400">容器数</th>
                    <th className="text-left py-3 px-2 text-xs font-medium text-slate-400">最后心跳</th>
                    <th className="text-right py-3 px-2 text-xs font-medium text-slate-400">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {nodes.map(n => (
                    <tr key={n.node_id} className="border-b border-slate-700 hover:bg-slate-700/30">
                      <td className="py-3 px-2">
                        <div>
                          <p className="text-sm font-medium text-slate-200">{n.name}</p>
                          <p className="text-xs text-slate-500 font-mono">{n.ip}:{n.agent_port}</p>
                        </div>
                      </td>
                      <td className="py-3 px-2"><StatusBadge status={n.status} /></td>
                      <td className="py-3 px-2 text-sm text-slate-300">{n.gpu_count}</td>
                      <td className="py-3 px-2 text-sm text-slate-300">
                        {Math.round(n.gpu_total_free_mb / 1024)} GB
                      </td>
                      <td className="py-3 px-2 text-sm text-slate-300">{n.container_count}</td>
                      <td className="py-3 px-2 text-xs text-slate-500">
                        {n.last_heartbeat
                          ? new Date(n.last_heartbeat).toLocaleString('zh-CN')
                          : '-'}
                      </td>
                      <td className="py-3 px-2 text-right">
                        <button
                          onClick={() => handleRemoveNode(n)}
                          disabled={removingNodeId === n.node_id}
                          className="p-1.5 rounded-lg hover:bg-slate-700 text-slate-500 hover:text-red-400 transition-colors disabled:opacity-50"
                          title="移除节点"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Card>
        )}

        {/* 租户管理 */}
        <Card className="p-6">
          <div className="flex items-center gap-2 mb-5">
            <Users className="w-5 h-5 text-brand-300" />
            <h3 className="font-semibold text-slate-100">租户管理</h3>
            <span className="text-sm text-slate-500">({tenants.length})</span>
          </div>

        {/* 列表工具栏：过滤与操作集中一行 */}
        <div className="flex items-center gap-3 mb-4 flex-wrap">
          <div className="relative w-80 max-w-full">
            <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-slate-500" />
            <input
              type="text"
              placeholder="搜索租户名称或 ID..."
              value={searchKeyword}
              onChange={(e) => setSearchKeyword(e.target.value)}
              className="w-full pl-9 pr-3.5 py-2 rounded-lg border border-slate-600 text-sm focus:outline-none focus:ring-2 focus:ring-slate-400 focus:border-transparent transition-all bg-slate-800"
            />
          </div>
          <button
            type="button"
            onClick={() => setShowDeleted(v => !v)}
            aria-pressed={showDeleted}
            className={`flex items-center gap-1.5 px-3 py-2 rounded-lg border text-sm transition-colors ${
              showDeleted
                ? 'bg-brand-600/15 border-brand-500 text-brand-300'
                : 'border-slate-600 text-slate-400 hover:border-slate-500 hover:text-slate-300'
            }`}
          >
            {showDeleted ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
            显示已删除
          </button>
          <div className="ml-auto">
            <Button onClick={() => setShowCreate(true)} size="sm">
              <Plus className="w-4 h-4" /> 创建租户
            </Button>
          </div>
        </div>

        {filteredTenants.length === 0 ? (
          <EmptyState
            icon={<Users className="w-12 h-12" />}
            title={searchKeyword ? '未找到匹配的租户' : '暂无租户'}
            description={searchKeyword ? `没有包含"${searchKeyword}"的租户` : '创建租户后可分配 Token 和资源配额'}
            action={!searchKeyword && <Button onClick={() => setShowCreate(true)} size="sm"><Plus className="w-4 h-4" /> 创建租户</Button>}
          />
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full">
              <thead>
                <tr className="border-b border-slate-700">
                  <th className="text-left py-3 px-2 text-xs font-medium text-slate-400">租户</th>
                  <th className="text-left py-3 px-2 text-xs font-medium text-slate-400">状态</th>
                  <th className="text-left py-3 px-2 text-xs font-medium text-slate-400">GPU 显存</th>
                  <th className="text-left py-3 px-2 text-xs font-medium text-slate-400">存储配额</th>
                  <th className="text-left py-3 px-2 text-xs font-medium text-slate-400">QPS</th>
                  <th className="text-left py-3 px-2 text-xs font-medium text-slate-400">并发上限</th>
                  <th className="text-left py-3 px-2 text-xs font-medium text-slate-400">创建时间</th>
                  <th className="text-right py-3 px-2 text-xs font-medium text-slate-400">操作</th>
                </tr>
              </thead>
              <tbody>
                {filteredTenants.map(t => (
                    <tr key={t.tenant_id} className="border-b border-slate-700 hover:bg-slate-700/30">
                      <td className="py-3 px-2">
                        <div>
                          <p className="text-sm font-medium text-slate-200">{t.name}</p>
                          <p className="text-xs text-slate-500 font-mono">{t.tenant_id}</p>
                        </div>
                      </td>
                      <td className="py-3 px-2"><StatusBadge status={t.status} /></td>
                      <td className="py-3 px-2 text-sm text-slate-300">{Math.round(t.gpu_memory_util * 100)}%</td>
                      <td className="py-3 px-2 text-sm text-slate-300">{t.storage_quota_gb} GB</td>
                      <td className="py-3 px-2 text-sm text-slate-300">{t.qps_limit}</td>
                      <td className="py-3 px-2 text-sm text-slate-300">{t.max_concurrent_services}</td>
                      <td className="py-3 px-2 text-xs text-slate-500">
                        {new Date(t.created_at).toLocaleDateString('zh-CN')}
                      </td>
                      <td className="py-3 px-2 text-right">
                        <div className="flex items-center gap-2 justify-end">
                          <button
                            onClick={() => handleRotateKey(t)}
                            disabled={Boolean(busyTenantId)}
                            className="p-1.5 rounded-lg hover:bg-slate-700 text-slate-500 hover:text-amber-300 transition-colors disabled:opacity-50"
                            title="轮换 API Key（仅展示一次）"
                          >
                            <KeyRound className="w-3.5 h-3.5" />
                          </button>
                          <button
                            onClick={() => handleEditQuota(t)}
                            disabled={Boolean(busyTenantId)}
                            className="p-1.5 rounded-lg hover:bg-slate-700 text-slate-500 hover:text-brand-300 transition-colors disabled:opacity-50"
                            title="编辑资源配额"
                          >
                            <Pencil className="w-3.5 h-3.5" />
                          </button>
                          <Select
                            value={t.status}
                            disabled={Boolean(busyTenantId)}
                            onChange={(e) => handleStatusChange(t.tenant_id, e.target.value)}
                            options={[
                              { value: 'active', label: '正常' },
                              { value: 'suspended', label: '暂停' },
                              { value: 'deleted', label: '删除' },
                            ]}
                            className="text-xs py-1.5 w-24"
                          />
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Card>
      </div>

      {/* 创建租户弹窗 */}
      <Modal
        open={showCreate}
        onClose={closeCreateModal}
        title={newTenantResult ? '租户创建成功' : '创建租户'}
        size="lg"
      >
        {newTenantResult ? (
          /* 创建成功，展示凭证 */
          <div className="space-y-4">
            <div className="flex items-center gap-2 p-4 bg-emerald-900/30 rounded-xl">
              <Activity className="w-5 h-5 text-emerald-400" />
              <span className="text-sm font-medium text-emerald-400">租户已创建，请保存以下凭证</span>
            </div>

            <div className="space-y-3">
              <div className="p-3 bg-slate-700/50 rounded-lg">
                <div className="flex items-center justify-between mb-1">
                  <span className="text-xs text-slate-400">租户 ID</span>
                  <button onClick={() => handleCopy(newTenantResult.tenant_id, '租户ID')} className="text-xs text-brand-400 hover:underline">
                    <Copy className="w-3 h-3 inline" /> 复制
                  </button>
                </div>
                <p className="text-sm font-mono text-slate-200">{newTenantResult.tenant_id}</p>
              </div>

              <div className="p-3 bg-slate-700/50 rounded-lg">
                <div className="flex items-center justify-between mb-1">
                  <span className="text-xs text-slate-400">API Key（租户登录凭证）</span>
                  <button onClick={() => handleCopy(newTenantResult.api_key, 'API Key')} className="text-xs text-brand-400 hover:underline">
                    <Copy className="w-3 h-3 inline" /> 复制
                  </button>
                </div>
                <p className="text-sm font-mono text-slate-200 break-all">{newTenantResult.api_key}</p>
              </div>
            </div>

            <p className="text-xs text-amber-400">
              ⚠️ API Key 仅展示这一次，关闭后无法再次查看；请立即复制并通过安全方式交给租户。
            </p>

            <div className="flex gap-3">
              <Button
                variant="outline"
                className="flex-1"
                onClick={() => { resetCreateForm(); setNewTenantResult(null) }}
              >
                再创建一个
              </Button>
              <Button className="flex-1" onClick={closeCreateModal}>
                我已保存，关闭
              </Button>
            </div>
          </div>
        ) : (
          /* 创建表单 */
          <div className="space-y-4">
            <Input
              label="租户名称"
              value={form.name}
              onChange={(e) => setForm({ ...form, name: e.target.value })}
              placeholder="例如: 客户A"
            />
            <div className="grid grid-cols-2 gap-4">
              <div>
                <label className="block text-sm font-medium text-slate-300 mb-1.5">GPU 显存利用率</label>
                <div className="flex items-center gap-2">
                  <input
                    type="range"
                    min="0.1"
                    max="0.9"
                    step="0.05"
                    value={form.gpu_memory_util}
                    onChange={(e) => setForm({ ...form, gpu_memory_util: parseFloat(e.target.value) })}
                    className="flex-1 accent-slate-400"
                  />
                  <span className="text-sm text-slate-300 w-12 text-right">{Math.round(form.gpu_memory_util * 100)}%</span>
                </div>
              </div>
              <Input
                label="最大上下文长度"
                type="number"
                value={form.max_model_len}
                onChange={(e) => setForm({ ...form, max_model_len: e.target.value })}
              />
              <Input
                label="存储配额 (GB)"
                type="number"
                value={form.storage_quota_gb}
                onChange={(e) => setForm({ ...form, storage_quota_gb: e.target.value })}
              />
              <Input
                label="QPS 限制"
                type="number"
                value={form.qps_limit}
                onChange={(e) => setForm({ ...form, qps_limit: e.target.value })}
              />
              <Input
                label="最大并发服务数"
                type="number"
                min="1"
                value={form.max_concurrent_services}
                onChange={(e) => setForm({ ...form, max_concurrent_services: e.target.value })}
              />
              <Input
                label="指定 GPU ID（可选）"
                value={form.gpu_device_ids}
                onChange={(e) => setForm({ ...form, gpu_device_ids: e.target.value })}
                placeholder="例如: 0 或 0,1"
                className="col-span-2"
              />
            </div>

            <div className="flex gap-3 pt-2">
              <Button variant="outline" className="flex-1" onClick={closeCreateModal} disabled={creating}>取消</Button>
              <Button className="flex-1" onClick={handleCreate} loading={creating}>
                <Plus className="w-4 h-4" /> 创建租户
              </Button>
            </div>
          </div>
        )}
      </Modal>

      {/* 轮换 API Key：仅本次响应展示 */}
      <Modal
        open={!!rotatedKey}
        onClose={() => setRotatedKey(null)}
        title="API Key 已轮换"
        size="md"
      >
        {rotatedKey && (
          <div className="space-y-4">
            <div className="p-3 bg-amber-900/30 border border-amber-800 rounded-lg text-xs text-amber-300">
              旧 API Key 与该租户已签发的 JWT 已失效。新 API Key 仅展示这一次，关闭后无法再次查看。
            </div>
            <div className="p-3 bg-slate-700/50 rounded-lg">
              <div className="flex items-center justify-between mb-1">
                <span className="text-xs text-slate-400">
                  {rotatedKey.name} · {rotatedKey.tenant_id}
                </span>
                <button
                  onClick={() => handleCopy(rotatedKey.api_key, '新 API Key')}
                  className="text-xs text-brand-400 hover:underline"
                >
                  <Copy className="w-3 h-3 inline" /> 复制
                </button>
              </div>
              <p className="text-sm font-mono text-slate-200 break-all">{rotatedKey.api_key}</p>
            </div>
            <Button className="w-full" onClick={() => setRotatedKey(null)}>
              我已保存，关闭
            </Button>
          </div>
        )}
      </Modal>

      {/* 编辑资源配额弹窗 */}
      <Modal
        open={!!editTenant}
        onClose={() => setEditTenant(null)}
        title={`编辑资源配额 - ${editTenant?.name || ''}`}
        size="md"
      >
        <div className="space-y-4">
          <div className="grid grid-cols-2 gap-4">
            <div>
              <label className="block text-sm font-medium text-slate-300 mb-1.5">GPU 显存利用率</label>
              <div className="flex items-center gap-2">
                <input
                  type="range"
                  min="0.1"
                  max="0.9"
                  step="0.05"
                  value={editForm.gpu_memory_util}
                  onChange={(e) => setEditForm({ ...editForm, gpu_memory_util: parseFloat(e.target.value) })}
                  className="flex-1 accent-slate-400"
                />
                <span className="text-sm text-slate-300 w-12 text-right">{Math.round(editForm.gpu_memory_util * 100)}%</span>
              </div>
            </div>
            <Input
              label="最大上下文长度"
              type="number"
              value={editForm.max_model_len}
              onChange={(e) => setEditForm({ ...editForm, max_model_len: e.target.value })}
            />
            <Input
              label="存储配额 (GB)"
              type="number"
              value={editForm.storage_quota_gb}
              onChange={(e) => setEditForm({ ...editForm, storage_quota_gb: e.target.value })}
            />
            <Input
              label="QPS 限制"
              type="number"
              value={editForm.qps_limit}
              onChange={(e) => setEditForm({ ...editForm, qps_limit: e.target.value })}
            />
            <Input
              label="最大并发服务数"
              type="number"
              min="1"
              value={editForm.max_concurrent_services}
              onChange={(e) => setEditForm({ ...editForm, max_concurrent_services: e.target.value })}
            />
            <Input
              label="指定 GPU ID（可选）"
              value={editForm.gpu_device_ids}
              onChange={(e) => setEditForm({ ...editForm, gpu_device_ids: e.target.value })}
              placeholder="例如: 0 或 0,1"
              className="col-span-2"
            />
          </div>

          <div className="flex gap-3 pt-2">
            <Button variant="outline" className="flex-1" onClick={() => setEditTenant(null)}>取消</Button>
            <Button className="flex-1" onClick={handleSaveQuota} loading={savingQuota}>
              保存配额
            </Button>
          </div>
        </div>
      </Modal>
    </div>
  )
}
