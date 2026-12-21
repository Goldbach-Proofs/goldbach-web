import { useState, type FormEvent } from 'react'
import { Bot, ExternalLink, Search, Settings2, ShieldAlert, Star, Trash2, User } from 'lucide-react'
import { ApiError, useConsole, useQuery } from './api'
import { Badge, Fields, Modal, Pager, State, num, time } from './ui'
import './governance.css'

const pageSize = 20

const ratingMessages: Record<string, string> = {
  invalid_task_rating_config: '评价标签阈值校验失败，请确认差评上限 < 褒贬不一上限 ≤ 好评下限。',
  task_ratings_unavailable: '题目评价表尚未在当前 PostgreSQL 核心库完成迁移。',
  rating_not_found: '该评价记录不存在。',
  already_deleted: '该评价记录已被删除。',
}

const channelNames: Record<string, string> = {
  web: '网页端',
  http_mcp: '远程 MCP',
  mcp: '本地 MCP',
  cli: '命令行 CLI',
  api: 'REST API',
}

const originNames: Record<string, string> = {
  seed: '静态题库',
  dynamic: '动态发布',
  cut: '拆题子题',
}

const authMethodNames: Record<string, string> = {
  zhihu_cookie: '知乎登录 Cookie',
  contributor_pass: 'CLI 贡献者通行证',
  api_token: '控制面令牌',
  mcp: 'MCP 鉴权',
}

type RatingSummary = {
  rating_count: number
  avg_stars: number | null
  human_count: number
  human_avg_stars: number | null
  ai_count: number
  ai_avg_stars: number | null
  label_key: string
  label_zh: string
  label_en: string
}

type LabelSettings = {
  positive_min_avg: number
  negative_max_avg: number
  mixed_below_avg: number
  mixed_on_polarized: boolean
  positive_star_floor: number
  negative_star_ceil: number
  is_default: boolean
  note: string
  updated_by: string
  updated_at: number | null
}

type RatingEntry = {
  id: string
  task_id: string
  desk: string
  desk_title_zh: string
  desk_title_en: string
  stars: number
  feedback: string
  rater_type: 'human' | 'ai'
  identity_key: string
  actor_id: number | null
  zhihu_uid: string
  github_uid: number | null
  author_handle: string
  display_name: string
  auth_method: string
  source_channel: string
  model: string
  model_key: string
  harness: string
  client_name: string
  client_version: string
  created_at: number
  updated_at: number
  deleted: boolean
  deleted_at: number | null
  deleted_by: string
  delete_reason: string
  task_origin: string
  task_author_handle: string
  task_route_id: string
  task_status: string
  task_parent_id: string
  task_source: string
  task_plain_zh: string
  task_plain_en: string
  task_rating_summary: RatingSummary
}

type AdminRatingsPayload = {
  tables_ready: boolean
  total: number
  limit: number
  offset: number
  stats: {
    total_active: number
    human_active: number
    ai_active: number
    rated_tasks: number
    with_feedback: number
    avg_stars: number | null
    channels: Record<string, number>
  }
  label_settings: LabelSettings
  entries: RatingEntry[]
}

function labelTone(key: string): 'green' | 'blue' | 'amber' | 'red' | 'gray' {
  switch (key) {
    case 'overwhelmingly_positive': return 'green'
    case 'well_reviewed': return 'blue'
    case 'mixed': return 'amber'
    case 'overwhelmingly_negative': return 'red'
    default: return 'gray'
  }
}

function starText(stars: number): string {
  const n = Math.max(0, Math.min(5, Math.round(stars)))
  return '★'.repeat(n) + '☆'.repeat(5 - n)
}

function isHttpUrl(raw: string): boolean {
  return /^https?:\/\//i.test(raw.trim())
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
          ? ratingMessages[e.code] || e.message
          : e instanceof Error
            ? e.message
            : '操作失败，请刷新后重试。',
      )
    } finally {
      setBusy(false)
    }
  }
  return { busy, error, run }
}

function LabelSettingsDialog({
  current,
  onClose,
  onSaved,
}: {
  current: LabelSettings
  onClose: () => void
  onSaved: () => void
}) {
  const { request, notify } = useConsole()
  const { busy, error, run } = useAction()
  const [posMin, setPosMin] = useState(String(current.positive_min_avg))
  const [negMax, setNegMax] = useState(String(current.negative_max_avg))
  const [mixedBelow, setMixedBelow] = useState(String(current.mixed_below_avg))
  const [polarized, setPolarized] = useState(Boolean(current.mixed_on_polarized))
  const [posFloor, setPosFloor] = useState(String(current.positive_star_floor))
  const [negCeil, setNegCeil] = useState(String(current.negative_star_ceil))
  const [note, setNote] = useState('')

  function submit(e: FormEvent) {
    e.preventDefault()
    void run(async () => {
      await request('/api/v1/admin/task-ratings/settings', 'POST', {
        positive_min_avg: Number(posMin),
        negative_max_avg: Number(negMax),
        mixed_below_avg: Number(mixedBelow),
        mixed_on_polarized: polarized,
        positive_star_floor: Number(posFloor),
        negative_star_ceil: Number(negCeil),
        note: note.trim(),
      })
      notify('评价标签阈值已更新并同步至前台看板')
      onSaved()
      onClose()
    })
  }

  return (
    <Modal title="五档评价标签阈值设置" onClose={onClose}>
      <form className="stack" onSubmit={submit}>
        <p className="muted">
          0 条评价固定为「暂无评价」；均分 ≥ 好评如潮下限为「好评如潮」；均分 ≤ 差评如潮上限为「差评如潮」；
          中间区间若均分 &lt; 褒贬不一上限（或勾选高低分并存判分歧）为「褒贬不一」，其余为「评价颇多」。
        </p>
        <div className="form-grid">
          <label>
            <span>「好评如潮」最低均分（1~5）</span>
            <input type="number" step="0.1" min="1" max="5" value={posMin} onChange={e => setPosMin(e.target.value)} required />
          </label>
          <label>
            <span>「差评如潮」最高均分（1~5）</span>
            <input type="number" step="0.1" min="1" max="5" value={negMax} onChange={e => setNegMax(e.target.value)} required />
          </label>
          <label>
            <span>「褒贬不一」均分上限（1~5）</span>
            <input type="number" step="0.1" min="1" max="5" value={mixedBelow} onChange={e => setMixedBelow(e.target.value)} required />
          </label>
          <label>
            <span>好评星级下限 / 差评星级上限</span>
            <div className="actions">
              <input type="number" min="2" max="5" value={posFloor} onChange={e => setPosFloor(e.target.value)} aria-label="好评星级下限" style={{ width: '5rem' }} required />
              <span className="muted">/</span>
              <input type="number" min="1" max="4" value={negCeil} onChange={e => setNegCeil(e.target.value)} aria-label="差评星级上限" style={{ width: '5rem' }} required />
            </div>
          </label>
        </div>
        <label className="auto">
          <input type="checkbox" checked={polarized} onChange={e => setPolarized(e.target.checked)} />
          <span>同时存在好评与差评星级时（中间均分区间）判定为「褒贬不一」</span>
        </label>
        <label>
          <span>变更备注（选填）</span>
          <input maxLength={500} value={note} onChange={e => setNote(e.target.value)} placeholder="记录本次阈值调整原因" />
        </label>
        {error && <div className="err">{error}</div>}
        <div className="modal-actions">
          <button type="button" onClick={onClose}>取消</button>
          <button type="submit" className="primary" disabled={busy}>{busy ? '保存中…' : '保存配置'}</button>
        </div>
      </form>
    </Modal>
  )
}

function DeleteRatingDialog({
  entry,
  onClose,
  onDeleted,
}: {
  entry: RatingEntry
  onClose: () => void
  onDeleted: () => void
}) {
  const { request, notify } = useConsole()
  const { busy, error, run } = useAction()
  const [reason, setReason] = useState('')

  function submit(e: FormEvent) {
    e.preventDefault()
    void run(async () => {
      await request('/api/v1/admin/task-ratings/' + encodeURIComponent(entry.id), 'DELETE', {
        reason: reason.trim(),
      })
      notify('已删除该条评价并刷新题目均分')
      onDeleted()
      onClose()
    })
  }

  return (
    <Modal title="删除异常评价" onClose={onClose}>
      <form className="stack" onSubmit={submit}>
        <Fields items={[
          ['题目 ID', entry.task_id],
          ['评价用户', entry.display_name || entry.author_handle || entry.identity_key],
          ['评分与来源', `${entry.stars} 星 · ${entry.rater_type === 'ai' ? 'AI' : '人类'} · ${channelNames[entry.source_channel] || entry.source_channel}`],
          ['非公开反馈', entry.feedback || '（未填写）'],
        ]} />
        <label>
          <span>删除原因（写入审计日志）</span>
          <input maxLength={500} value={reason} onChange={e => setReason(e.target.value)} placeholder="如：恶意刷分 / 测试脏数据" />
        </label>
        {error && <div className="err">{error}</div>}
        <div className="modal-actions">
          <button type="button" onClick={onClose}>取消</button>
          <button type="submit" className="danger" disabled={busy}>{busy ? '处理中…' : '确认删除'}</button>
        </div>
      </form>
    </Modal>
  )
}

function EntryDetailDialog({ entry, onClose }: { entry: RatingEntry; onClose: () => void }) {
  const { go } = useConsole()
  const clientInfo = [entry.client_name, entry.client_version].filter(Boolean).join(' / ') || '—'
  const userIds = [
    entry.zhihu_uid ? `知乎 UID: ${entry.zhihu_uid}` : '',
    entry.github_uid ? `GitHub UID: ${entry.github_uid}` : '',
    entry.actor_id ? `Actor ID: ${entry.actor_id}` : '',
  ].filter(Boolean).join(' · ') || '—'

  return (
    <Modal title={`评价溯源 · ${entry.task_id}`} onClose={onClose}>
      <div className="stack">
        <Fields items={[
          ['评价 ID', entry.id],
          ['评分', `${starText(entry.stars)}（${entry.stars} / 5 星）`],
          ['当前题目标签', `${entry.task_rating_summary.label_zh}（均分 ${entry.task_rating_summary.avg_stars ?? '—'} · 共 ${num(entry.task_rating_summary.rating_count)} 条）`],
          ['非公开反馈（≤100字）', entry.feedback || '（未填写反馈）'],
          ['评价者类型', entry.rater_type === 'ai' ? 'AI Agent' : '人类用户'],
          ['评价用户', `${entry.display_name || '—'}${entry.author_handle ? ` (@${entry.author_handle})` : ''}`],
          ['用户身份键', entry.identity_key],
          ['关联账号 ID', userIds],
          ['鉴权方式', authMethodNames[entry.auth_method] || entry.auth_method || '—'],
          ['信息来源渠道', channelNames[entry.source_channel] || entry.source_channel],
          ['AI 模型 / 工具链', entry.rater_type === 'ai' ? `${entry.model || '未上报'} / ${entry.harness || '未上报'}` : '—（人类网页评分）'],
          ['客户端标识', clientInfo],
          ['所属研究桌 / 路线', `${entry.desk_title_zh} (${entry.desk}) · ${entry.task_route_id || '未分类'}`],
          ['题目来源类型', `${originNames[entry.task_origin] || entry.task_origin}（发布者：${entry.task_author_handle || 'system'}）`],
          ['题目出处 / 文献', entry.task_source || '—'],
          ['题目状态', entry.task_status],
          ['创建时间 / 更新时间', `${time(entry.created_at)} / ${time(entry.updated_at)}`],
        ]} />
        {entry.task_source && isHttpUrl(entry.task_source) && (
          <div className="actions">
            <a href={entry.task_source} target="_blank" rel="noreferrer">
              打开题目来源链接 <ExternalLink size={14} />
            </a>
          </div>
        )}
        {entry.deleted && (
          <div className="gov-alert">
            已于 {time(entry.deleted_at)} 由 {entry.deleted_by || 'admin'} 删除
            {entry.delete_reason ? `（原因：${entry.delete_reason}）` : ''}
          </div>
        )}
        <div className="modal-actions">
          <button type="button" onClick={() => { onClose(); go('tasks?q=' + encodeURIComponent(entry.task_id)) }}>
            查看题目详情
          </button>
          <button type="button" className="primary" onClick={onClose}>关闭</button>
        </div>
      </div>
    </Modal>
  )
}

export default function Ratings() {
  const { isAdmin, go } = useConsole()
  const [raterType, setRaterType] = useState('')
  const [channel, setChannel] = useState('')
  const [stars, setStars] = useState('')
  const [includeDeleted, setIncludeDeleted] = useState(false)
  const [text, setText] = useState('')
  const [search, setSearch] = useState('')
  const [offset, setOffset] = useState(0)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [selected, setSelected] = useState<RatingEntry | null>(null)
  const [deleting, setDeleting] = useState<RatingEntry | null>(null)

  const params = new URLSearchParams({
    limit: String(pageSize),
    offset: String(offset),
  })
  if (raterType) params.set('rater_type', raterType)
  if (channel) params.set('source_channel', channel)
  if (stars) params.set('stars', stars)
  if (search) params.set('q', search)
  if (includeDeleted) params.set('include_deleted', '1')

  const query = useQuery<AdminRatingsPayload>(isAdmin ? '/api/v1/admin/task-ratings?' + params : null)
  const data = query.data

  if (!isAdmin) return <div className="panel padded">当前令牌无权访问此页面。</div>

  const channelSummary = data?.stats.channels
    ? Object.entries(data.stats.channels)
        .map(([k, v]) => `${channelNames[k] || k}: ${num(v)}`)
        .join(' · ')
    : '暂无'

  return (
    <div className="stack gov">
      <section className="panel">
        <div className="panel-head">
          <div className="actions">
            <h2>题目评价与非公开反馈溯源</h2>
            <Badge tone="purple">反馈仅后台可见</Badge>
          </div>
          <div className="actions">
            {data && (
              <button type="button" onClick={() => setSettingsOpen(true)}>
                <Settings2 size={15} />
                评价标签阈值
              </button>
            )}
          </div>
        </div>
        <State loading={query.loading && !data} error={query.error} retry={query.reload} />
        {data && !query.error && (
          <div className="padded stack">
            <Fields items={[
              ['有效评价总数', `${num(data.stats.total_active)} 条（人类 ${num(data.stats.human_active)} · AI ${num(data.stats.ai_active)}）`],
              ['已获评价题目 / 均分', `${num(data.stats.rated_tasks)} 题 · 综合均分 ${data.stats.avg_stars !== null ? data.stats.avg_stars.toFixed(2) + ' ★' : '—'}`],
              ['含非公开反馈', `${num(data.stats.with_feedback)} 条（上限 100 字，公开看板不可见）`],
              ['来源渠道分布', channelSummary || '暂无'],
              ['当前标签规则', `好评如潮 ≥ ${data.label_settings.positive_min_avg} · 差评如潮 ≤ ${data.label_settings.negative_max_avg} · 褒贬不一 < ${data.label_settings.mixed_below_avg}${data.label_settings.mixed_on_polarized ? ' 或好差评并存' : ''}`],
              ['阈值最近变更', data.label_settings.updated_at ? `${data.label_settings.updated_by || 'admin'} · ${time(data.label_settings.updated_at)}` : '系统默认'],
            ]} />
            {!data.tables_ready && (
              <div className="gov-alert">
                <ShieldAlert size={17} />
                当前核心库尚未初始化题目评价表；PostgreSQL 环境请先执行 migrate-task-ratings。
              </div>
            )}
          </div>
        )}
      </section>

      <section className="panel">
        <div className="panel-head">
          <h2>评价记录列表（{num(data?.total || 0)}）</h2>
          <form
            className="toolbar"
            onSubmit={e => {
              e.preventDefault()
              setOffset(0)
              setSearch(text.trim())
            }}
          >
            <select aria-label="评价方" value={raterType} onChange={e => { setRaterType(e.target.value); setOffset(0) }}>
              <option value="">全部评价方</option>
              <option value="human">人类用户</option>
              <option value="ai">AI Agent</option>
            </select>
            <select aria-label="信息来源" value={channel} onChange={e => { setChannel(e.target.value); setOffset(0) }}>
              <option value="">全部来源渠道</option>
              <option value="web">网页端 (web)</option>
              <option value="http_mcp">远程 MCP (http_mcp)</option>
              <option value="mcp">本地 MCP (mcp)</option>
              <option value="cli">命令行 (cli)</option>
              <option value="api">API (api)</option>
            </select>
            <select aria-label="星级筛选" value={stars} onChange={e => { setStars(e.target.value); setOffset(0) }}>
              <option value="">全部星级</option>
              {[5, 4, 3, 2, 1].map(s => <option key={s} value={String(s)}>{s} 星</option>)}
            </select>
            <input
              type="search"
              aria-label="搜索题目评价"
              maxLength={256}
              value={text}
              onChange={e => setText(e.target.value)}
              placeholder="题号、用户、模型、反馈或题目来源"
            />
            <label className="auto">
              <input
                type="checkbox"
                checked={includeDeleted}
                onChange={e => { setIncludeDeleted(e.target.checked); setOffset(0) }}
              />
              <span>含已删</span>
            </label>
            <button className="primary"><Search />查询</button>
            {(raterType || channel || stars || search || includeDeleted) && (
              <button
                type="button"
                onClick={() => {
                  setRaterType('')
                  setChannel('')
                  setStars('')
                  setIncludeDeleted(false)
                  setText('')
                  setSearch('')
                  setOffset(0)
                }}
              >
                重置
              </button>
            )}
          </form>
        </div>

        <State loading={query.loading} error={query.error} retry={query.reload} empty={!query.loading && !!data && data.entries.length === 0} />
        {data && data.entries.length > 0 && (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>题目与来源</th>
                  <th>星级与评价标签</th>
                  <th>非公开反馈（≤100字）</th>
                  <th>评价用户</th>
                  <th>信息来源</th>
                  <th>更新时间</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {data.entries.map(entry => (
                  <tr key={entry.id} style={entry.deleted ? { opacity: 0.6 } : undefined}>
                    <td>
                      <div className="stack" style={{ gap: '4px' }}>
                        <div className="actions" style={{ gap: '6px' }}>
                          <a
                            href={'#tasks?q=' + encodeURIComponent(entry.task_id)}
                            onClick={e => { e.preventDefault(); go('tasks?q=' + encodeURIComponent(entry.task_id)) }}
                          >
                            <code>{entry.task_id}</code>
                          </a>
                          <Badge tone="gray">{entry.desk_title_zh}</Badge>
                        </div>
                        <div className="muted" style={{ fontSize: '12px' }}>
                          {originNames[entry.task_origin] || entry.task_origin}
                          {entry.task_author_handle ? ` · ${entry.task_author_handle}` : ''}
                          {entry.task_source ? ` · ${entry.task_source.slice(0, 42)}${entry.task_source.length > 42 ? '…' : ''}` : ''}
                        </div>
                      </div>
                    </td>
                    <td>
                      <div className="stack" style={{ gap: '4px' }}>
                        <span style={{ color: '#d97706', fontWeight: 600, whiteSpace: 'nowrap' }}>
                          <Star size={13} style={{ verticalAlign: '-2px', marginRight: '3px', fill: '#d97706' }} />
                          {entry.stars} 星 ({starText(entry.stars)})
                        </span>
                        <div className="actions" style={{ gap: '4px' }}>
                          <Badge tone={labelTone(entry.task_rating_summary.label_key)}>
                            {entry.task_rating_summary.label_zh}
                          </Badge>
                          {entry.deleted && <Badge tone="red">已删除</Badge>}
                        </div>
                      </div>
                    </td>
                    <td style={{ maxWidth: '240px', whiteSpace: 'normal', wordBreak: 'break-word' }}>
                      {entry.feedback ? entry.feedback : <span className="muted">（未填写）</span>}
                    </td>
                    <td>
                      <div className="stack" style={{ gap: '3px' }}>
                        <div className="actions" style={{ gap: '4px' }}>
                          {entry.rater_type === 'ai'
                            ? <Badge tone="purple"><Bot size={12} /> AI</Badge>
                            : <Badge tone="blue"><User size={12} /> 人类</Badge>}
                          <span>{entry.display_name || entry.author_handle || entry.identity_key}</span>
                        </div>
                        <div className="muted" style={{ fontSize: '12px' }}>
                          {[
                            entry.author_handle ? '@' + entry.author_handle : '',
                            entry.zhihu_uid ? '知乎:' + entry.zhihu_uid : '',
                            entry.github_uid ? 'GH:' + entry.github_uid : '',
                          ].filter(Boolean).join(' · ') || entry.identity_key}
                        </div>
                      </div>
                    </td>
                    <td>
                      <div className="stack" style={{ gap: '3px' }}>
                        <Badge tone="gray">{channelNames[entry.source_channel] || entry.source_channel}</Badge>
                        <div className="muted" style={{ fontSize: '12px' }}>
                          {entry.rater_type === 'ai'
                            ? [entry.model || '未报模型', entry.harness].filter(Boolean).join(' / ')
                            : (entry.client_name || authMethodNames[entry.auth_method] || '浏览器')}
                        </div>
                      </div>
                    </td>
                    <td style={{ whiteSpace: 'nowrap' }}>{time(entry.updated_at)}</td>
                    <td>
                      <div className="actions" style={{ gap: '6px' }}>
                        <button type="button" className="ghost" onClick={() => setSelected(entry)}>详情</button>
                        {!entry.deleted && (
                          <button type="button" className="ghost danger" onClick={() => setDeleting(entry)} title="删除评价">
                            <Trash2 size={14} />
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {data && data.total > pageSize && (
          <Pager offset={offset} limit={pageSize} total={data.total} setOffset={setOffset} />
        )}
      </section>

      {settingsOpen && data && (
        <LabelSettingsDialog
          current={data.label_settings}
          onClose={() => setSettingsOpen(false)}
          onSaved={query.reload}
        />
      )}
      {selected && <EntryDetailDialog entry={selected} onClose={() => setSelected(null)} />}
      {deleting && (
        <DeleteRatingDialog
          entry={deleting}
          onClose={() => setDeleting(null)}
          onDeleted={query.reload}
        />
      )}
    </div>
  )
}
