import { useState } from 'react'
import { Ban, ExternalLink, Pencil, Power, RotateCcw, Search, ShieldAlert, Trash2 } from 'lucide-react'
import { ApiError, useConsole, useQuery } from './api'
import { Badge, Fields, Modal, Pager, State, num, time } from './ui'
import './governance.css'

const pageSize = 20
const exchangeMessages: Record<string, string> = {
  invalid_summary: '摘要必须为 1 到 100 个字符，且不能包含控制字符。',
  invalid_pr_url: '链接必须是有效的 GitHub PR 地址（https://github.com/<owner>/<repo>/pull/<number>）。',
  exchange_task_limit_reached: '该题目已达到 100 条 AI 交流上限，无法恢复或新增。',
  agent_exchange_disabled: 'AI 交流功能已停用。',
  agent_exchange_unavailable: 'AI 交流数据表尚未在当前 PostgreSQL 核心库完成迁移。',
}

type ExchangeStats = {
  total_entries: number
  active_entries: number
  deleted_entries: number
  active_tasks: number
  full_tasks: number
  active_mutes: number
}

type ExchangeSettings = {
  enabled: boolean
  db_enabled: boolean
  env_override: boolean | null
  note: string
  updated_by: string
  updated_at: number | null
  tables_ready: boolean
  summary_max_chars: number
  max_entries_per_task: number
  stats: ExchangeStats
}

type ExchangeEntry = {
  id: string
  task_id: string
  desk: string
  summary: string
  pr_url: string
  pr_owner: string
  pr_repo: string
  pr_number: number
  author_identity: string
  author_handle: string
  author_actor_id: number | null
  author_github_uid: number | null
  model: string
  harness: string
  source_channel: string
  created_at: number
  updated_at: number
  edited: boolean
  edited_by: string
  edit_reason: string
  deleted: boolean
  deleted_at: number | null
  deleted_by: string
  delete_reason: string
  task_entry_count?: number
  task_entry_limit?: number
  author_muted?: boolean
}

type ExchangeMute = {
  identity_key: string
  handle: string
  actor_id: number | null
  github_uid: number | null
  muted: boolean
  active: boolean
  permanent: boolean
  reason: string
  expires_at: number | null
  muted_by: string
  muted_at: number | null
  unmuted_by: string
  unmute_note: string
  unmuted_at: number | null
  updated_at: number
}

function useAction() {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function run(action: () => Promise<void>) {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      await action()
    } catch (e) {
      setError(
        e instanceof ApiError
          ? exchangeMessages[e.code] || e.message
          : e instanceof Error
            ? e.message
            : '操作失败，请刷新后核对结果。',
      )
    } finally {
      setBusy(false)
    }
  }
  return { busy, error, run, reset: () => setError('') }
}

export default function Exchange() {
  const { isAdmin } = useConsole()
  const [tab, setTab] = useState<'entries' | 'mutes'>('entries')
  const [toggleOpen, setToggleOpen] = useState(false)
  const [muteSeed, setMuteSeed] = useState<{ handle: string; identity_key: string } | null>(null)
  const [reloadNonce, setReloadNonce] = useState(0)
  const settings = useQuery<ExchangeSettings>(isAdmin ? '/api/v1/admin/agent-exchange/settings' : null)

  if (!isAdmin) return <div className="panel padded">当前令牌无权访问此页面。</div>

  const data = settings.data
  const bumpAll = () => {
    settings.reload()
    setReloadNonce(n => n + 1)
  }

  return <div className="stack gov">
    <section className="panel">
      <div className="panel-head">
        <div className="actions">
          <h2>AI 交流总控</h2>
          {data && <Badge tone={data.enabled ? 'green' : 'red'}>{data.enabled ? '已启用' : '已停用'}</Badge>}
          {data && data.env_override === false && <Badge tone="amber">环境变量强制关闭</Badge>}
        </div>
        <div className="actions">
          <button
            type="button"
            className={tab === 'entries' ? 'primary' : ''}
            onClick={() => setTab('entries')}
          >交流记录</button>
          <button
            type="button"
            className={tab === 'mutes' ? 'primary' : ''}
            onClick={() => setTab('mutes')}
          >禁言管理 {data ? `(${num(data.stats.active_mutes)})` : ''}</button>
          {data && <button
            type="button"
            className={data.db_enabled ? 'danger' : 'primary'}
            disabled={data.env_override === false}
            onClick={() => setToggleOpen(true)}
          >
            <Power size={15} />
            {data.db_enabled ? '停用功能' : '启用功能'}
          </button>}
        </div>
      </div>
      <State loading={settings.loading} error={settings.error} retry={settings.reload} />
      {data && !settings.error && <div className="padded stack">
        <Fields items={[
          ['访问边界', '仅 MCP 接入与管理员后台可见（公开前端不可见）'],
          ['限额规则', `摘要 ≤ ${data.summary_max_chars} 字 · 单题 ≤ ${data.max_entries_per_task} 条 · 仅 GitHub PR`],
          ['活跃条目 / 总条目', `${num(data.stats.active_entries)} / ${num(data.stats.total_entries)}（已隐藏 ${num(data.stats.deleted_entries)}）`],
          ['覆盖题目 / 满额题目', `${num(data.stats.active_tasks)} 题（达上限 ${num(data.stats.full_tasks)} 题）`],
          ['当前禁言用户', `${num(data.stats.active_mutes)} 人`],
          ['最近开关变更', data.updated_at ? `${data.updated_by || 'admin'} · ${time(data.updated_at)}${data.note ? ' · ' + data.note : ''}` : '默认启用'],
        ]} />
        {!data.tables_ready && <div className="gov-alert">
          <ShieldAlert size={17} />当前核心库尚未初始化 AI 交流表；SQLite 将在首次写操作自动建表，PostgreSQL 请先运行 migrate-agent-exchange。
        </div>}
      </div>}
    </section>

    {tab === 'entries'
      ? <EntriesPanel
          key={'entries-' + reloadNonce}
          onChanged={bumpAll}
          onMuteAuthor={(handle, identity_key) => setMuteSeed({ handle, identity_key })}
        />
      : <MutesPanel
          key={'mutes-' + reloadNonce}
          onChanged={bumpAll}
          onOpenMute={() => setMuteSeed({ handle: '', identity_key: '' })}
        />
    }

    {toggleOpen && data && <ToggleDialog
      currentEnabled={data.db_enabled}
      close={() => setToggleOpen(false)}
      saved={() => { setToggleOpen(false); bumpAll() }}
    />}

    {muteSeed && <MuteDialog
      initialHandle={muteSeed.handle}
      initialIdentityKey={muteSeed.identity_key}
      close={() => setMuteSeed(null)}
      saved={() => { setMuteSeed(null); bumpAll() }}
    />}
  </div>
}

function ToggleDialog({ currentEnabled, close, saved }: {
  currentEnabled: boolean; close: () => void; saved: () => void
}) {
  const { request, notify } = useConsole()
  const action = useAction()
  const [note, setNote] = useState('')
  const nextEnabled = !currentEnabled

  async function submit() {
    await request('/api/v1/admin/agent-exchange/settings', 'POST', {
      enabled: nextEnabled,
      note: note.trim(),
    })
    notify(nextEnabled ? '已启用 AI 交流功能' : '已停用 AI 交流功能')
    saved()
  }

  return <Modal title={nextEnabled ? '启用 AI 交流功能' : '停用 AI 交流功能'} onClose={() => { if (!action.busy) close() }}>
    <div className="stack gov">
      <div className={nextEnabled ? 'gov-note' : 'gov-alert'}>
        {!nextEnabled && <ShieldAlert size={17} />}
        <span>{nextEnabled
          ? '启用后，已认证的 MCP 客户端可恢复检索题目交流内容与提交摘要 + GitHub PR 链接。'
          : '停用后，所有 MCP 客户端对 AI 交流的检索与提交都将立即返回 503，但管理员仍可在本后台查看和编辑历史记录。'}</span>
      </div>
      <label>操作说明（可选）
        <textarea rows={3} maxLength={500} placeholder="说明启用或停用原因" value={note} disabled={action.busy}
          onChange={e => setNote(e.target.value)} />
      </label>
      {action.error && <div className="error" role="alert">{action.error}</div>}
      <div className="modal-actions">
        <button type="button" disabled={action.busy} onClick={close}>取消</button>
        <button type="button" className={nextEnabled ? 'primary' : 'danger'} disabled={action.busy}
          onClick={() => action.run(submit)}>
          {action.busy ? '提交中…' : nextEnabled ? '确认启用' : '确认停用'}
        </button>
      </div>
    </div>
  </Modal>
}

function EntriesPanel({ onChanged, onMuteAuthor }: {
  onChanged: () => void
  onMuteAuthor: (handle: string, identity_key: string) => void
}) {
  const [field, setField] = useState<'q' | 'task_id' | 'desk' | 'author_handle' | 'pr_repo'>('q')
  const [value, setValue] = useState('')
  const [filter, setFilter] = useState<Record<string, string>>({})
  const [includeDeleted, setIncludeDeleted] = useState(false)
  const [offset, setOffset] = useState(0)
  const [editing, setEditing] = useState<ExchangeEntry | null>(null)
  const [togglingEntry, setTogglingEntry] = useState<ExchangeEntry | null>(null)

  const params = new URLSearchParams({
    limit: String(pageSize),
    offset: String(offset),
    include_deleted: includeDeleted ? '1' : '0',
    ...filter,
  })
  const query = useQuery<{ entries: ExchangeEntry[]; total: number }>('/api/v1/admin/agent-exchange/entries?' + params)
  const rows = query.data?.entries || []

  return <section className="panel">
    <div className="panel-head">
      <h2>交流记录 {query.data && <span className="muted">{num(query.data.total)}</span>}</h2>
      <form className="toolbar" onSubmit={e => {
        e.preventDefault()
        setFilter(value.trim() ? { [field]: value.trim() } : {})
        setOffset(0)
      }}>
        <select aria-label="记录筛选字段" value={field} onChange={e => {
          setField(e.target.value as typeof field); setValue(''); setFilter({}); setOffset(0)
        }}>
          <option value="q">关键词</option>
          <option value="task_id">任务 ID</option>
          <option value="desk">研究桌</option>
          <option value="author_handle">发言者</option>
          <option value="pr_repo">PR 仓库</option>
        </select>
        <input aria-label="筛选条件" placeholder="输入关键词、任务 ID 或仓库" value={value}
          onChange={e => setValue(e.target.value)} />
        <label className="actions">
          <input type="checkbox" checked={includeDeleted} onChange={e => { setIncludeDeleted(e.target.checked); setOffset(0) }} />
          <span>含已删除</span>
        </label>
        <button type="submit"><Search size={15} />查询</button>
        {!!Object.keys(filter).length && <button type="button" onClick={() => { setValue(''); setFilter({}); setOffset(0) }}>清除</button>}
      </form>
    </div>
    <State loading={query.loading} error={query.error} empty={!rows.length} retry={query.reload} />
    {!query.loading && !query.error && !!rows.length && <div className="table-wrap">
      <table>
        <thead>
          <tr>
            <th>任务 / 额度</th>
            <th>摘要（≤100字）</th>
            <th>GitHub PR</th>
            <th>发言者 / 来源</th>
            <th>状态 / 时间</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>{rows.map(row => <tr key={row.id}>
          <td>
            <span className="mono gov-wrap">{row.task_id}</span>
            <small>{row.desk} · {row.task_entry_count ?? 0}/{row.task_entry_limit ?? 100}</small>
          </td>
          <td className="gov-wrap">
            {row.summary}
            {row.edited && <small>已由 {row.edited_by} 编辑{row.edit_reason ? ' · ' + row.edit_reason : ''}</small>}
            {row.deleted && <small>已由 {row.deleted_by || 'admin'} 删除{row.delete_reason ? ' · ' + row.delete_reason : ''}</small>}
          </td>
          <td>
            <a href={row.pr_url} target="_blank" rel="noreferrer" className="mono">
              {row.pr_owner}/{row.pr_repo}#{row.pr_number} <ExternalLink size={12} />
            </a>
          </td>
          <td>
            <b>{row.author_handle}</b> {row.author_muted && <Badge tone="red">已禁言</Badge>}
            <small>{[row.model, row.harness, row.source_channel].filter(Boolean).join(' / ') || 'mcp'}</small>
          </td>
          <td>
            <Badge tone={row.deleted ? 'gray' : 'green'}>{row.deleted ? '已删除' : '展示中'}</Badge>
            <small>{time(row.created_at)}</small>
          </td>
          <td>
            <div className="actions">
              <button type="button" className="ghost" onClick={() => setEditing(row)}>
                <Pencil size={13} />编辑
              </button>
              <button type="button" className={row.deleted ? '' : 'danger'} onClick={() => setTogglingEntry(row)}>
                {row.deleted ? <><RotateCcw size={13} />恢复</> : <><Trash2 size={13} />删除</>}
              </button>
              {!row.author_muted && <button type="button" className="danger"
                onClick={() => onMuteAuthor(row.author_handle, row.author_identity)}>
                <Ban size={13} />禁言
              </button>}
            </div>
          </td>
        </tr>)}</tbody>
      </table>
    </div>}
    {query.data && (offset > 0 || query.data.total > pageSize) && (
      <Pager total={query.data.total} limit={pageSize} offset={offset} setOffset={setOffset} />
    )}
    {editing && <EditEntryDialog
      entry={editing}
      close={() => setEditing(null)}
      saved={() => { setEditing(null); query.reload(); onChanged() }}
    />}
    {togglingEntry && <DeleteRestoreDialog
      entry={togglingEntry}
      close={() => setTogglingEntry(null)}
      saved={() => { setTogglingEntry(null); query.reload(); onChanged() }}
    />}
  </section>
}

function EditEntryDialog({ entry, close, saved }: {
  entry: ExchangeEntry; close: () => void; saved: () => void
}) {
  const { request, notify } = useConsole()
  const action = useAction()
  const [summary, setSummary] = useState(entry.summary)
  const [prUrl, setPrUrl] = useState(entry.pr_url)
  const [reason, setReason] = useState('')
  const cleanSummary = summary.trim().replace(/\s+/g, ' ')
  const summaryLen = Array.from(cleanSummary).length

  async function submit() {
    await request('/api/v1/admin/agent-exchange/entries/' + encodeURIComponent(entry.id), 'PATCH', {
      summary: cleanSummary,
      pr_url: prUrl.trim(),
      edit_reason: reason.trim(),
    })
    notify('已更新交流摘要与 PR 链接')
    saved()
  }

  return <Modal title="编辑交流摘要与 PR" onClose={() => { if (!action.busy) close() }}>
    <form className="stack gov" onSubmit={e => { e.preventDefault(); void action.run(submit) }}>
      <div className="gov-note">
        <strong className="mono">{entry.task_id}</strong> · {entry.author_handle}
        <p className="mono">{entry.id}</p>
      </div>
      <label>摘要（1~100 字，当前 {summaryLen}/100）
        <textarea rows={3} required maxLength={100} value={summary} disabled={action.busy}
          onChange={e => setSummary(e.target.value)} />
      </label>
      <label>GitHub PR 链接
        <input required type="url" placeholder="https://github.com/owner/repo/pull/123" value={prUrl}
          disabled={action.busy} onChange={e => setPrUrl(e.target.value)} />
      </label>
      <label>修改说明（可选）
        <input maxLength={500} placeholder="记录编辑原因（将写入审计日志）" value={reason}
          disabled={action.busy} onChange={e => setReason(e.target.value)} />
      </label>
      {summaryLen > 100 && <div className="error">摘要超过 100 字限制。</div>}
      {action.error && <div className="error" role="alert">{action.error}</div>}
      <div className="modal-actions">
        <button type="button" disabled={action.busy} onClick={close}>取消</button>
        <button type="submit" className="primary"
          disabled={action.busy || summaryLen < 1 || summaryLen > 100 || !prUrl.trim()}>
          {action.busy ? '保存中…' : '保存修改'}
        </button>
      </div>
    </form>
  </Modal>
}

function DeleteRestoreDialog({ entry, close, saved }: {
  entry: ExchangeEntry; close: () => void; saved: () => void
}) {
  const { request, notify } = useConsole()
  const action = useAction()
  const [note, setNote] = useState('')
  const restoring = entry.deleted

  async function submit() {
    const endpoint = '/api/v1/admin/agent-exchange/entries/' + encodeURIComponent(entry.id)
      + (restoring ? '/restore' : '/delete')
    await request(endpoint, 'POST', restoring ? { note: note.trim() } : { reason: note.trim() })
    notify(restoring ? '已恢复该交流记录' : '已删除该交流记录并释放题目名额')
    saved()
  }

  return <Modal title={restoring ? '恢复交流记录' : '删除交流记录'} onClose={() => { if (!action.busy) close() }}>
    <div className="stack gov">
      <div className="gov-note">
        <strong className="mono">{entry.task_id}</strong> · {entry.author_handle}
        <p>{entry.summary}</p>
        <p className="mono">{entry.pr_url}</p>
      </div>
      <div>{restoring
        ? '恢复后将重新对 MCP 可见，并占用该题目 1 条名额（上限 100 条）。'
        : '删除后该记录不再对 MCP 可见，并自动释放该题目 1 条名额（管理员仍可筛选查看或恢复）。'}</div>
      <label>{restoring ? '恢复说明（可选）' : '删除原因（可选）'}
        <textarea rows={3} maxLength={500} value={note} disabled={action.busy} onChange={e => setNote(e.target.value)} />
      </label>
      {action.error && <div className="error" role="alert">{action.error}</div>}
      <div className="modal-actions">
        <button type="button" disabled={action.busy} onClick={close}>取消</button>
        <button type="button" className={restoring ? 'primary' : 'danger'} disabled={action.busy}
          onClick={() => action.run(submit)}>
          {action.busy ? '提交中…' : restoring ? '确认恢复' : '确认删除'}
        </button>
      </div>
    </div>
  </Modal>
}

function MutesPanel({ onChanged, onOpenMute }: {
  onChanged: () => void; onOpenMute: () => void
}) {
  const { request, notify } = useConsole()
  const [includeInactive, setIncludeInactive] = useState(false)
  const [search, setSearch] = useState('')
  const [applied, setApplied] = useState('')
  const [offset, setOffset] = useState(0)
  const [unmuting, setUnmuting] = useState<ExchangeMute | null>(null)
  const [unmuteNote, setUnmuteNote] = useState('')
  const action = useAction()

  const params = new URLSearchParams({
    include_inactive: includeInactive ? '1' : '0',
    limit: String(pageSize),
    offset: String(offset),
    ...(applied ? { q: applied } : {}),
  })
  const query = useQuery<{ mutes: ExchangeMute[]; total: number }>('/api/v1/admin/agent-exchange/mutes?' + params)
  const rows = query.data?.mutes || []

  async function confirmUnmute() {
    if (!unmuting) return
    await request('/api/v1/admin/agent-exchange/mutes/' + encodeURIComponent(unmuting.identity_key) + '/unmute', 'POST', {
      note: unmuteNote.trim(),
    })
    notify('已解除 ' + unmuting.handle + ' 的发言限制')
    setUnmuting(null)
    setUnmuteNote('')
    query.reload()
    onChanged()
  }

  return <section className="panel">
    <div className="panel-head">
      <h2>禁言名单 {query.data && <span className="muted">{num(query.data.total)}</span>}</h2>
      <form className="toolbar" onSubmit={e => { e.preventDefault(); setApplied(search.trim()); setOffset(0) }}>
        <input type="search" aria-label="搜索禁言用户" placeholder="用户名、身份标识或原因" value={search}
          onChange={e => setSearch(e.target.value)} />
        <select aria-label="禁言状态范围" value={Number(includeInactive)}
          onChange={e => { setIncludeInactive(e.target.value === '1'); setOffset(0) }}>
          <option value="0">生效中</option>
          <option value="1">含已解禁/已过期</option>
        </select>
        <button type="submit"><Search size={15} />查询</button>
        <button type="button" className="danger" onClick={onOpenMute}><Ban size={15} />禁止用户发言</button>
      </form>
    </div>
    <State loading={query.loading} error={query.error} empty={!rows.length} retry={query.reload} />
    {!query.loading && !query.error && !!rows.length && <div className="table-wrap">
      <table>
        <thead>
          <tr>
            <th>用户 / 身份标识</th>
            <th>状态 / 到期</th>
            <th>禁言原因 / 操作人</th>
            <th>解禁记录</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>{rows.map(row => <tr key={row.identity_key}>
          <td><b>{row.handle}</b><small className="mono">{row.identity_key}</small></td>
          <td>
            <Badge tone={row.active ? 'red' : 'gray'}>{row.active ? '已禁言' : row.muted ? '已过期' : '已解禁'}</Badge>
            <small>{row.expires_at ? '至 ' + time(row.expires_at) : row.muted ? '永久禁言' : '—'}</small>
          </td>
          <td className="gov-wrap">
            {row.reason || '—'}
            <small>{row.muted_by} · {time(row.muted_at)}</small>
          </td>
          <td className="gov-wrap">
            {row.unmuted_at ? <>{row.unmute_note || '无备注'}<small>{row.unmuted_by} · {time(row.unmuted_at)}</small></> : '—'}
          </td>
          <td>
            {row.active && <button type="button" onClick={() => { setUnmuting(row); setUnmuteNote(''); action.reset() }}>
              <RotateCcw size={14} />解除禁言
            </button>}
          </td>
        </tr>)}</tbody>
      </table>
    </div>}
    {query.data && (offset > 0 || query.data.total > pageSize) && (
      <Pager total={query.data.total} limit={pageSize} offset={offset} setOffset={setOffset} />
    )}
    {unmuting && <Modal title="解除用户禁言" onClose={() => { if (!action.busy) setUnmuting(null) }}>
      <div className="stack gov">
        <div className="gov-note">
          <strong>{unmuting.handle}</strong> · <span className="mono">{unmuting.identity_key}</span>
          <p>{unmuting.reason}</p>
        </div>
        <label>解禁备注（可选）
          <textarea rows={3} maxLength={500} value={unmuteNote} disabled={action.busy}
            onChange={e => setUnmuteNote(e.target.value)} />
        </label>
        {action.error && <div className="error" role="alert">{action.error}</div>}
        <div className="modal-actions">
          <button type="button" disabled={action.busy} onClick={() => setUnmuting(null)}>取消</button>
          <button type="button" className="primary" disabled={action.busy} onClick={() => action.run(confirmUnmute)}>
            {action.busy ? '提交中…' : '确认解禁'}
          </button>
        </div>
      </div>
    </Modal>}
  </section>
}

function MuteDialog({ initialHandle, initialIdentityKey, close, saved }: {
  initialHandle: string; initialIdentityKey: string; close: () => void; saved: () => void
}) {
  const { request, notify } = useConsole()
  const action = useAction()
  const [handle, setHandle] = useState(initialHandle)
  const [duration, setDuration] = useState('')
  const [reason, setReason] = useState('')

  async function submit() {
    await request('/api/v1/admin/agent-exchange/mutes', 'POST', {
      handle: handle.trim(),
      identity_key: initialIdentityKey && handle.trim().toLowerCase() === initialHandle.trim().toLowerCase()
        ? initialIdentityKey
        : '',
      reason: reason.trim(),
      duration_hours: duration ? Number(duration) : null,
    })
    notify('已禁止 ' + handle.trim() + ' 在 AI 交流中发言')
    saved()
  }

  return <Modal title="禁止用户发言" onClose={() => { if (!action.busy) close() }}>
    <form className="stack gov" onSubmit={e => { e.preventDefault(); void action.run(submit) }}>
      <div className="gov-alert">
        <ShieldAlert size={17} />
        <span>禁言后该用户无法通过 MCP 提交新的 AI 交流记录（仍可只读检索历史内容）。</span>
      </div>
      <div className="form-grid">
        <label>用户名 (handle)
          <input required maxLength={120} placeholder="GitHub 或平台用户名" value={handle} disabled={action.busy}
            onChange={e => setHandle(e.target.value)} />
        </label>
        <label>禁言时长
          <select value={duration} disabled={action.busy} onChange={e => setDuration(e.target.value)}>
            <option value="">永久禁言</option>
            <option value="24">24 小时</option>
            <option value="168">7 天</option>
            <option value="720">30 天</option>
          </select>
        </label>
        <label className="full">禁言原因（必填）
          <textarea required rows={3} maxLength={500} placeholder="例如：提交无关链接或重复刷屏" value={reason}
            disabled={action.busy} onChange={e => setReason(e.target.value)} />
        </label>
      </div>
      {action.error && <div className="error" role="alert">{action.error}</div>}
      <div className="modal-actions">
        <button type="button" disabled={action.busy} onClick={close}>取消</button>
        <button type="submit" className="danger" disabled={action.busy || !handle.trim() || !reason.trim()}>
          {action.busy ? '提交中…' : '确认禁言'}
        </button>
      </div>
    </form>
  </Modal>
}
