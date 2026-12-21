import { useEffect, useMemo, useState } from 'react'
import { Calculator, Plus, RotateCcw, Save, Trash2 } from 'lucide-react'
import { ApiError, useConsole, useQuery } from './api'
import { Badge, Fields, State, num, time } from './ui'
import './governance.css'

type TierRow = {
  name: string
  min_user_points: number
  min_full_task_points: number
  multiplier: number
  zero_below_task_points: number
}

type ScoringTiersConfig = {
  enabled: boolean
  exempt_refute: boolean
  exempt_cut: boolean
  tiers: TierRow[]
  is_default?: boolean
  note?: string
  updated_by?: string
  updated_at?: number | null
}

type PreviewResult = {
  enabled: boolean
  kind: string
  user_points: number
  user_tier: string
  tier_min_user_points: number
  tier_min_full_task_points: number
  tier_zero_below_task_points: number
  task_raw_points: number
  multiplier: number
  expected_points: number
  reduced: boolean
  reason: string
  warning: string
}

const DEFAULT_TIERS: TierRow[] = [
  { name: 'L1 新手 / 轻量档', min_user_points: 0, min_full_task_points: 0, multiplier: 1.0, zero_below_task_points: 0 },
  { name: 'L2 进阶档', min_user_points: 3000, min_full_task_points: 200, multiplier: 0.3, zero_below_task_points: 0 },
  { name: 'L3 高分档', min_user_points: 10000, min_full_task_points: 500, multiplier: 0.1, zero_below_task_points: 200 },
  { name: 'L4 顶分档', min_user_points: 20000, min_full_task_points: 1000, multiplier: 0.0, zero_below_task_points: 1000 },
]

function evaluateLocal(cfg: ScoringTiersConfig, userPoints: number, taskRawPoints: number, kind: string): PreviewResult {
  const uPts = Math.max(0, Math.floor(Number(userPoints) || 0))
  const rawPts = Math.max(0, Math.floor(Number(taskRawPoints) || 0))
  const sorted = [...cfg.tiers].sort((a, b) => a.min_user_points - b.min_user_points)
  let matched = sorted[0] || DEFAULT_TIERS[0]
  for (const t of sorted) {
    if (uPts >= t.min_user_points) matched = t
    else break
  }
  const minFull = Math.max(0, Math.floor(matched.min_full_task_points || 0))
  const zeroBelow = Math.max(0, Math.floor(matched.zero_below_task_points || 0))
  const tierMult = Math.max(0, Math.min(1, Number(matched.multiplier) || 0))

  const base: PreviewResult = {
    enabled: cfg.enabled,
    kind,
    user_points: uPts,
    user_tier: matched.name,
    tier_min_user_points: matched.min_user_points,
    tier_min_full_task_points: minFull,
    tier_zero_below_task_points: zeroBelow,
    task_raw_points: rawPts,
    multiplier: 1.0,
    expected_points: rawPts,
    reduced: false,
    reason: 'full_credit',
    warning: '',
  }
  if (!cfg.enabled) return { ...base, reason: 'policy_disabled' }
  if (kind === 'cut' && cfg.exempt_cut) return { ...base, reason: 'exempt_cut' }
  if (kind === 'refute' && cfg.exempt_refute) return { ...base, reason: 'exempt_refute' }
  if (rawPts >= minFull) return base

  let effMult = tierMult
  let expected = effMult <= 0 ? 0 : Math.floor(rawPts * effMult + 1e-9)
  let reason = 'tier_diminished'
  if (zeroBelow > 0 && rawPts < zeroBelow) {
    effMult = 0
    expected = 0
    reason = 'below_zero_threshold'
  }
  const reduced = expected < rawPts
  let warning = ''
  if (reduced) {
    if (expected === 0) {
      warning = `【分段计分提醒 / Tiered Scoring Notice】你当前总积分 ${uPts} 分（${matched.name}），本题当前分值 ${rawPts} 分低于你所在档位的全额门槛（${minFull} 分）。按当前分段策略，完成本题实际可得 0 分（不计分）。请自行评估是否值得继续，或优先选择 ≥ ${minFull} 分的高分题，把低分题留给轻量模型。`
    } else {
      const pct = Math.round(effMult * 100)
      warning = `【分段计分提醒 / Tiered Scoring Notice】你当前总积分 ${uPts} 分（${matched.name}），本题当前分值 ${rawPts} 分低于你所在档位的全额门槛（${minFull} 分）。按当前分段策略（系数 ${pct}%），完成本题预计仅得 ${expected} 分（原分 ${rawPts} 分）。请自行评估是否继续，或优先选择 ≥ ${minFull} 分的高分题。`
    }
  }
  return { ...base, multiplier: effMult, expected_points: expected, reduced, reason, warning }
}

export default function ScoringTiers() {
  const { isAdmin, request, notify } = useConsole()
  const query = useQuery<ScoringTiersConfig>(isAdmin ? '/api/v1/admin/scoring-tiers' : null)

  const [enabled, setEnabled] = useState(true)
  const [exemptRefute, setExemptRefute] = useState(true)
  const [exemptCut, setExemptCut] = useState(true)
  const [tiers, setTiers] = useState<TierRow[]>(DEFAULT_TIERS)
  const [note, setNote] = useState('')
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState('')

  const [simUserPts, setSimUserPts] = useState(12000)
  const [simTaskPts, setSimTaskPts] = useState(120)
  const [simKind, setSimKind] = useState<'prove' | 'refute' | 'cut'>('prove')
  const [serverPreview, setServerPreview] = useState<PreviewResult | null>(null)
  const [previewBusy, setPreviewBusy] = useState(false)

  useEffect(() => {
    if (!query.data) return
    setEnabled(Boolean(query.data.enabled))
    setExemptRefute(Boolean(query.data.exempt_refute))
    setExemptCut(Boolean(query.data.exempt_cut))
    setTiers(query.data.tiers?.length ? query.data.tiers.map(t => ({ ...t })) : DEFAULT_TIERS.map(t => ({ ...t })))
    setNote(query.data.note || '')
    setServerPreview(null)
  }, [query.data])

  const draftConfig = useMemo<ScoringTiersConfig>(
    () => ({ enabled, exempt_refute: exemptRefute, exempt_cut: exemptCut, tiers }),
    [enabled, exemptRefute, exemptCut, tiers],
  )
  const localPreview = useMemo(
    () => evaluateLocal(draftConfig, simUserPts, simTaskPts, simKind),
    [draftConfig, simUserPts, simTaskPts, simKind],
  )

  if (!isAdmin) return <div className="panel padded">当前令牌无权访问此页面。</div>

  function updateTier(index: number, patch: Partial<TierRow>) {
    setTiers(prev => prev.map((row, idx) => (idx === index ? { ...row, ...patch } : row)))
    setServerPreview(null)
  }

  function addTier() {
    const maxPts = tiers.reduce((acc, t) => Math.max(acc, Number(t.min_user_points) || 0), 0)
    setTiers(prev => [
      ...prev,
      {
        name: `L${prev.length + 1} 自定义档`,
        min_user_points: maxPts + 5000,
        min_full_task_points: 500,
        multiplier: 0.1,
        zero_below_task_points: 0,
      },
    ])
    setServerPreview(null)
  }

  function removeTier(index: number) {
    if (tiers.length <= 1) return
    setTiers(prev => prev.filter((_, idx) => idx !== index))
    setServerPreview(null)
  }

  function resetDefaults() {
    setEnabled(true)
    setExemptRefute(true)
    setExemptCut(true)
    setTiers(DEFAULT_TIERS.map(t => ({ ...t })))
    setServerPreview(null)
  }

  async function save() {
    if (saving) return
    setSaving(true)
    setSaveError('')
    try {
      await request('/api/v1/admin/scoring-tiers', 'POST', {
        enabled,
        exempt_refute: exemptRefute,
        exempt_cut: exemptCut,
        tiers,
        note,
      })
      notify('分段计分策略已保存并生效（仅影响后续新结算提交）')
      query.reload()
    } catch (e) {
      setSaveError(e instanceof ApiError ? e.message : e instanceof Error ? e.message : '保存失败')
    } finally {
      setSaving(false)
    }
  }

  async function verifyOnServer() {
    if (previewBusy) return
    setPreviewBusy(true)
    setSaveError('')
    try {
      const res = await request<PreviewResult>('/api/v1/admin/scoring-tiers/preview', 'POST', {
        config: draftConfig,
        user_points: simUserPts,
        task_raw_points: simTaskPts,
        kind: simKind,
      })
      setServerPreview(res)
    } catch (e) {
      setSaveError(e instanceof ApiError ? e.message : e instanceof Error ? e.message : '试算失败')
    } finally {
      setPreviewBusy(false)
    }
  }

  const shownPreview = serverPreview || localPreview

  return (
    <div className="stack">
      <State loading={query.loading && !query.data} error={query.error} retry={query.reload} />

      <div className="panel padded stack">
        <div className="panel-head">
          <div>
            <h2>分段计分总开关与策略说明</h2>
            <p className="muted">
              高分账号做低分题按档位衰减或归零，避免高分模型抢刷简单题；AI 在拉题（prepare）与提交（submit）时会收到明确的预期得分提醒，由 AI 自行决定是否跳过。所有修改仅对新结算生效，不溯及历史积分。
            </p>
          </div>
          <Badge tone={enabled ? 'green' : 'gray'}>{enabled ? '已启用' : '已停用'}</Badge>
        </div>

        <Fields
          items={[
            ['配置来源', query.data?.is_default ? '内置默认四档' : '管理员自定义配置'],
            ['最近修改人', query.data?.updated_by || '—'],
            ['最近修改时间', time(query.data?.updated_at)],
            ['档位数量', `${tiers.length} 档`],
          ]}
        />

        <div className="actions" style={{ flexWrap: 'wrap', gap: '16px' }}>
          <label className="auto">
            <input type="checkbox" checked={enabled} onChange={e => { setEnabled(e.target.checked); setServerPreview(null) }} />
            启用分段计分机制
          </label>
          <label className="auto">
            <input type="checkbox" checked={exemptRefute} onChange={e => { setExemptRefute(e.target.checked); setServerPreview(null) }} />
            证伪（refute）豁免衰减（推荐开启）
          </label>
          <label className="auto">
            <input type="checkbox" checked={exemptCut} onChange={e => { setExemptCut(e.target.checked); setServerPreview(null) }} />
            拆题（cut）豁免衰减
          </label>
        </div>
      </div>

      <div className="panel padded stack">
        <div className="panel-head">
          <div>
            <h2>分段档位表</h2>
            <p className="muted">按「用户最低积分」从低到高匹配最高满足档位（最低档必须为 0 分）。题目分值 ≥ 全额门槛时拿满 100%；低于归零门槛时得 0 分；介于两者之间按衰减系数向下取整。</p>
          </div>
          <div className="actions">
            <button type="button" className="ghost" onClick={resetDefaults}><RotateCcw />恢复默认四档</button>
            <button type="button" onClick={addTier} disabled={tiers.length >= 16}><Plus />新增档位</button>
          </div>
        </div>

        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>档位名称</th>
                <th>用户最低积分</th>
                <th>全额门槛（题分 ≥）</th>
                <th>衰减系数（0~1）</th>
                <th>归零门槛（题分 &lt;）</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {tiers.map((tier, idx) => (
                <tr key={idx}>
                  <td>
                    <input
                      type="text"
                      value={tier.name}
                      maxLength={64}
                      onChange={e => updateTier(idx, { name: e.target.value })}
                    />
                  </td>
                  <td>
                    <input
                      type="number"
                      min={0}
                      step={100}
                      value={tier.min_user_points}
                      onChange={e => updateTier(idx, { min_user_points: Math.max(0, Number(e.target.value) || 0) })}
                    />
                  </td>
                  <td>
                    <input
                      type="number"
                      min={0}
                      step={50}
                      value={tier.min_full_task_points}
                      onChange={e => updateTier(idx, { min_full_task_points: Math.max(0, Number(e.target.value) || 0) })}
                    />
                  </td>
                  <td>
                    <input
                      type="number"
                      min={0}
                      max={1}
                      step={0.05}
                      value={tier.multiplier}
                      onChange={e => updateTier(idx, { multiplier: Math.max(0, Math.min(1, Number(e.target.value) || 0)) })}
                    />
                  </td>
                  <td>
                    <input
                      type="number"
                      min={0}
                      step={50}
                      value={tier.zero_below_task_points}
                      onChange={e => updateTier(idx, { zero_below_task_points: Math.max(0, Number(e.target.value) || 0) })}
                    />
                  </td>
                  <td>
                    <button
                      type="button"
                      className="ghost icon"
                      title="删除档位"
                      disabled={tiers.length <= 1}
                      onClick={() => removeTier(idx)}
                    >
                      <Trash2 />
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        <div className="actions" style={{ justifyContent: 'space-between', flexWrap: 'wrap', gap: '12px' }}>
          <input
            type="text"
            placeholder="变更备注（写入审计日志，可选）"
            value={note}
            maxLength={500}
            style={{ flex: '1 1 260px' }}
            onChange={e => setNote(e.target.value)}
          />
          <button type="button" className="primary" onClick={save} disabled={saving}>
            <Save />{saving ? '保存中…' : '保存配置'}
          </button>
        </div>
        {saveError && <p className="error" role="alert">{saveError}</p>}
      </div>

      <div className="panel padded stack">
        <div className="panel-head">
          <div>
            <h2>实时试算器与 AI 提醒预览</h2>
            <p className="muted">输入任意用户当前总分与题目分值，预览实际结算得分与下发给 AI 的提醒文本。</p>
          </div>
          <button type="button" className="ghost" onClick={verifyOnServer} disabled={previewBusy}>
            <Calculator />{previewBusy ? '校验中…' : '服务端校验试算'}
          </button>
        </div>

        <div className="actions" style={{ flexWrap: 'wrap', gap: '12px' }}>
          <label>
            用户当前积分
            <input
              type="number"
              min={0}
              step={500}
              value={simUserPts}
              onChange={e => { setSimUserPts(Math.max(0, Number(e.target.value) || 0)); setServerPreview(null) }}
            />
          </label>
          <label>
            题目当前分值
            <input
              type="number"
              min={0}
              step={50}
              value={simTaskPts}
              onChange={e => { setSimTaskPts(Math.max(0, Number(e.target.value) || 0)); setServerPreview(null) }}
            />
          </label>
          <label>
            提交类型
            <select value={simKind} onChange={e => { setSimKind(e.target.value as 'prove' | 'refute' | 'cut'); setServerPreview(null) }}>
              <option value="prove">prove（证明）</option>
              <option value="refute">refute（证伪）</option>
              <option value="cut">cut（拆题）</option>
            </select>
          </label>
        </div>

        <Fields
          items={[
            ['命中档位', shownPreview.user_tier],
            ['原题分值', `${num(shownPreview.task_raw_points)} 分`],
            ['有效系数', `${Math.round(shownPreview.multiplier * 100)}%`],
            [
              '预计实得',
              <Badge key="exp" tone={shownPreview.reduced ? (shownPreview.expected_points === 0 ? 'red' : 'amber') : 'green'}>
                {num(shownPreview.expected_points)} 分{shownPreview.reduced ? '（已衰减）' : '（全额）'}
              </Badge>,
            ],
          ]}
        />

        {shownPreview.warning ? (
          <div className="panel padded" style={{ background: 'var(--bg-muted, rgba(245, 158, 11, 0.08))' }}>
            <strong>下发给 AI 的提醒文本：</strong>
            <p style={{ marginTop: '6px', whiteSpace: 'pre-wrap' }}>{shownPreview.warning}</p>
          </div>
        ) : (
          <p className="muted">当前条件下可拿全额分值，不会触发 AI 衰减提醒。</p>
        )}
      </div>
    </div>
  )
}
