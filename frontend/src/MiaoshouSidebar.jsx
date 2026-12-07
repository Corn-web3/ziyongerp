import React, { useEffect, useState } from 'react'
import { api, formatTime, Icon } from './ui'
import './miaoshou-sidebar.css'

const EMPTY_FORM = {
  id: null,
  name: '',
  app_key: '',
  app_secret: '',
  sub_account_id: '',
  activate: true,
}

function summarizeShops(shops) {
  if (!Array.isArray(shops) || !shops.length) return '尚未同步店铺'
  if (shops.length <= 2) return shops.join('、')
  return `${shops.slice(0, 2).join('、')} 等 ${shops.length} 店`
}

export default function MiaoshouSidebar({ config, onSwitched, onUpdated }) {
  const accounts = config?.accounts || []
  const canSwitch = config?.can_switch !== false
  const busyReason = config?.busy_reason || ''
  const [formOpen, setFormOpen] = useState(false)
  const [form, setForm] = useState(EMPTY_FORM)
  const [editingMeta, setEditingMeta] = useState(null)
  const [showSecret, setShowSecret] = useState(false)
  const [saving, setSaving] = useState(false)
  const [testing, setTesting] = useState(false)
  const [switchingId, setSwitchingId] = useState(null)
  const [deletingId, setDeletingId] = useState(null)
  const [confirmDeleteId, setConfirmDeleteId] = useState(null)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [testState, setTestState] = useState(null)

  const mustCreate = Boolean(config && accounts.length === 0)
  const showForm = formOpen || mustCreate

  useEffect(() => {
    if (!notice) return
    const timer = setTimeout(() => setNotice(''), 4500)
    return () => clearTimeout(timer)
  }, [notice])

  function openAdd() {
    setForm({
      ...EMPTY_FORM,
      name: `妙手账号 ${accounts.length + 1}`,
      activate: canSwitch,
    })
    setEditingMeta(null)
    setShowSecret(false)
    setError('')
    setTestState(null)
    setConfirmDeleteId(null)
    setFormOpen(true)
  }

  function openEdit(account) {
    setForm({
      id: account.id,
      name: account.name || '',
      app_key: '',
      app_secret: '',
      sub_account_id: account.sub_account_id || '',
      activate: false,
    })
    setEditingMeta(account)
    setShowSecret(false)
    setError('')
    setTestState(null)
    setConfirmDeleteId(null)
    setFormOpen(true)
  }

  function closeForm() {
    if (saving || testing) return
    setFormOpen(false)
    setEditingMeta(null)
    setShowSecret(false)
    setTestState(null)
    setError('')
  }

  function updateField(key, value) {
    setForm(prev => ({ ...prev, [key]: value }))
    setError('')
    if (key !== 'name' && key !== 'activate') setTestState(null)
  }

  async function testConnection() {
    if (testing || saving) return
    const payload = {}
    if (form.id) payload.account_id = form.id
    if (form.app_key.trim()) payload.app_key = form.app_key.trim()
    if (form.app_secret.trim()) payload.app_secret = form.app_secret.trim()
    payload.sub_account_id = form.sub_account_id.trim()
    if (!form.id && (!payload.app_key || !payload.app_secret)) {
      setTestState({ ok: false, message: '请先填写妙手 AppKey 和 AppSecret 再测试连接。' })
      return
    }
    setTesting(true)
    setTestState(null)
    setError('')
    try {
      const reply = await api('/api/miaoshou/accounts/test', 'POST', undefined, payload)
      setTestState({ ok: true, message: reply.message || '连接成功。' })
    } catch (err) {
      setTestState({ ok: false, message: err.message })
    } finally {
      setTesting(false)
    }
  }

  async function submitForm(event) {
    event.preventDefault()
    if (saving || testing) return
    const name = form.name.trim()
    const app_key = form.app_key.trim()
    const app_secret = form.app_secret.trim()
    const sub_account_id = form.sub_account_id.trim()
    if (!name) {
      setError('请填写账号名称，方便区分多个妙手账号。')
      return
    }
    if (!form.id && (!app_key || !app_secret)) {
      setError('新增账号需要同时填写妙手 AppKey 和 AppSecret。')
      return
    }
    setSaving(true)
    setError('')
    try {
      const isEdit = Boolean(form.id)
      const previousActiveId = config?.active_id
      const previousScope = config?.scope
      const payload = isEdit
        ? {
            name,
            sub_account_id,
            ...(app_key ? { app_key } : {}),
            ...(app_secret ? { app_secret } : {}),
            ...(!editingMeta?.active && form.activate ? { activate: true } : {}),
          }
        : {
            name,
            app_key,
            app_secret,
            sub_account_id,
            activate: Boolean(form.activate),
          }
      const url = isEdit ? `/api/miaoshou/accounts/${encodeURIComponent(form.id)}` : '/api/miaoshou/accounts'
      const next = await api(url, 'POST', undefined, payload)
      setFormOpen(false)
      setEditingMeta(null)
      setForm(EMPTY_FORM)
      setShowSecret(false)
      setTestState(null)
      const switched = next.active_id !== previousActiveId || next.scope !== previousScope
      setNotice(isEdit
        ? (switched ? `已更新并切换到「${name}」` : `已保存「${name}」的配置`)
        : (switched ? `已添加并切换到「${name}」` : `已保存「${name}」到本地`))
      if (switched) await onSwitched(next)
      else await onUpdated(next)
    } catch (err) {
      setError(err.message)
    } finally {
      setSaving(false)
    }
  }

  async function activateAccount(account) {
    if (switchingId || saving || deletingId || account.active || !canSwitch) return
    setSwitchingId(account.id)
    setError('')
    setConfirmDeleteId(null)
    try {
      const next = await api(`/api/miaoshou/accounts/${encodeURIComponent(account.id)}/activate`, 'POST')
      setNotice(`已切换到「${account.name}」`)
      await onSwitched(next)
    } catch (err) {
      setError(err.message)
    } finally {
      setSwitchingId(null)
    }
  }

  async function deleteAccount(account) {
    if (deletingId || saving || switchingId) return
    setDeletingId(account.id)
    setError('')
    try {
      const previousActiveId = config?.active_id
      const previousScope = config?.scope
      const next = await api(`/api/miaoshou/accounts/${encodeURIComponent(account.id)}/delete`, 'POST')
      setConfirmDeleteId(null)
      if (form.id === account.id) {
        setFormOpen(false)
        setEditingMeta(null)
      }
      const switched = next.active_id !== previousActiveId || next.scope !== previousScope
      setNotice(`已移除「${account.name}」的本地配置`)
      if (switched) await onSwitched(next)
      else await onUpdated(next)
    } catch (err) {
      setError(err.message)
    } finally {
      setDeletingId(null)
    }
  }

  const busy = Boolean(saving || testing || switchingId || deletingId)

  return <aside className="account-sidebar" aria-label="妙手账号与 API 配置">
    <header className="account-sidebar-head">
      <div className="account-sidebar-title">
        <Icon name="key" size={16} />
        <h2>妙手账号</h2>
        <span className="account-count">{accounts.length} 个</span>
      </div>
      <button type="button" className="account-add-btn" disabled={busy}
        onClick={() => showForm && !form.id && !mustCreate ? closeForm() : openAdd()}>
        <Icon name="plus" size={13} />{showForm && !form.id && !mustCreate ? '收起' : '添加账号'}
      </button>
    </header>

    <div className="account-sidebar-body">
      {!canSwitch && busyReason && <div className="notice warn account-notice" role="status">
        <Icon name="info" size={15} /><span>{busyReason}</span>
      </div>}

      {notice && <div className="notice account-notice" role="status">
        <Icon name="circled" size={15} /><span>{notice}</span>
        <button type="button" className="text-btn" onClick={() => setNotice('')} aria-label="关闭提示">
          <Icon name="close" size={14} />
        </button>
      </div>}

      {error && <div className="notice warn account-notice" role="alert">
        <Icon name="info" size={15} /><span>{error}</span>
      </div>}

      {showForm && <form className="account-form" onSubmit={submitForm} autoComplete="off">
        <div className="account-form-head">
          <h3>{form.id ? `编辑「${editingMeta?.name || ''}」` : '配置新的妙手账号'}</h3>
          {!mustCreate && <button type="button" className="text-btn" disabled={busy} onClick={closeForm}>取消</button>}
        </div>
        <fieldset disabled={busy}>
          <label>
            账号名称
            <input type="text" required maxLength={40} value={form.name}
              placeholder="例如：主账号、二号店"
              onChange={e => updateField('name', e.target.value)} />
          </label>
          <label>
            妙手 AppKey（API）
            <input type="text" required={!form.id} maxLength={256} value={form.app_key}
              autoComplete="off" autoCapitalize="none" spellCheck={false}
              placeholder={form.id ? `已保存 ${editingMeta?.app_key_masked || ''}，留空不变` : '填写妙手应用 AppKey'}
              onChange={e => updateField('app_key', e.target.value)} />
          </label>
          <label>
            妙手 AppSecret（Token / 密钥）
            <div className="secret-field">
              <input type={showSecret ? 'text' : 'password'} required={!form.id} maxLength={512} value={form.app_secret}
                autoComplete="off" autoCapitalize="none" spellCheck={false}
                placeholder={form.id ? '已保存密钥，留空保持不变' : '填写妙手应用 AppSecret'}
                onChange={e => updateField('app_secret', e.target.value)} />
              <button type="button" className="secret-toggle" aria-label={showSecret ? '隐藏密钥' : '显示密钥'}
                aria-pressed={showSecret} onClick={() => setShowSecret(v => !v)}>
                <Icon name={showSecret ? 'eyeOff' : 'eye'} size={15} />
              </button>
            </div>
          </label>
          <label>
            <span>子账号 ID <small>选填，主账号留空</small></span>
            <input type="text" maxLength={100} value={form.sub_account_id}
              autoComplete="off" autoCapitalize="none" spellCheck={false}
              placeholder="使用子账号授权时填写"
              onChange={e => updateField('sub_account_id', e.target.value)} />
          </label>
          {(!form.id || !editingMeta?.active) && <label className="account-check">
            <input type="checkbox" checked={Boolean(form.activate)} disabled={!canSwitch && !mustCreate}
              onChange={e => updateField('activate', e.target.checked)} />
            保存后立即切换到此账号
          </label>}
        </fieldset>
        {testState && <div className={'account-test-result ' + (testState.ok ? 'ok' : 'err')} role="status">
          {testState.message}
        </div>}
        <div className="account-form-actions">
          <button type="button" className="account-test-btn" disabled={busy} onClick={testConnection}>
            {testing ? '测试中…' : '测试连接'}
          </button>
          <div className="account-form-submit">
            <button type="submit" className="sync-btn" disabled={busy}>
              {saving ? '保存中…' : form.id ? '保存修改' : form.activate ? '保存并切换' : '保存账号'}
            </button>
          </div>
        </div>
      </form>}

      {accounts.length === 0 ? <div className="account-empty">
        <p>填写妙手开放平台的 AppKey 与 AppSecret 保存后，工作台会自动为该账号建立独立商品库。</p>
      </div> : <ul className="account-list" aria-label="已保存的妙手账号列表">
        {accounts.map(acc => {
          const stats = acc.stats || {}
          const switching = switchingId === acc.id
          const confirmingDelete = confirmDeleteId === acc.id
          const deleteBlocked = acc.active && !canSwitch
          return <li key={acc.id}>
            <div className={'account-card' + (acc.active ? ' active' : '')}>
              <div className="account-card-top">
                <div className="account-card-name">
                  <span className="account-dot" aria-hidden="true" />
                  <strong title={acc.name}>{acc.name}</strong>
                </div>
                {acc.active
                  ? <span className="account-active-badge">当前使用</span>
                  : <button type="button" className="account-switch-btn"
                      disabled={busy || !canSwitch}
                      title={!canSwitch ? busyReason : `切换到「${acc.name}」`}
                      onClick={() => activateAccount(acc)}>
                      {switching ? '切换中…' : '切换'}
                    </button>}
              </div>

              <div className="account-meta">
                <span>Key {acc.app_key_masked}</span>
                {acc.sub_account_id && <span>子账号 {acc.sub_account_id}</span>}
              </div>

              <div className="account-stats">
                <span className="account-shops" title={summarizeShops(stats.shops)}>
                  <Icon name="shop" size={13} />{summarizeShops(stats.shops)}
                </span>
                <div className="account-stat-numbers">
                  <span>商品 <b>{(stats.total || 0).toLocaleString('zh-CN')}</b></span>
                  <span>已完成 <b>{(stats.completed || 0).toLocaleString('zh-CN')}</b></span>
                  {stats.synced_at && <span>同步 {formatTime(stats.synced_at)}</span>}
                </div>
              </div>

              <div className="account-card-actions">
                <button type="button" className="account-action-btn" disabled={busy}
                  onClick={() => openEdit(acc)}>
                  <Icon name="edit" size={12} />编辑
                </button>
                <button type="button" className="account-action-btn danger"
                  disabled={busy || deleteBlocked}
                  title={deleteBlocked ? busyReason : '移除本地保存的账号配置'}
                  onClick={() => setConfirmDeleteId(confirmingDelete ? null : acc.id)}>
                  <Icon name="trash" size={12} />删除
                </button>
              </div>

              {confirmingDelete && <div className="account-delete-confirm" role="alert">
                <span>仅移除本地保存的密钥配置，该账号在数据库中的历史生成记录会继续保留。确认删除「{acc.name}」？</span>
                <div>
                  <button type="button" className="text-btn" disabled={busy}
                    onClick={() => setConfirmDeleteId(null)}>取消</button>
                  <button type="button" className="account-action-btn danger" disabled={busy}
                    onClick={() => deleteAccount(acc)}>
                    {deletingId === acc.id ? '删除中…' : '确认删除'}
                  </button>
                </div>
              </div>}
            </div>
          </li>
        })}
      </ul>}
    </div>

    <footer className="account-sidebar-foot">
      <Icon name="database" size={14} />
      <span>账号密钥仅保存在本机。每个妙手账号的商品列表、生成结果、回传记录、预检与类目配置均独立隔离存储。</span>
    </footer>
  </aside>
}
