import { useState } from 'react'
import { AlertTriangle, Coins, Gauge, HardDriveDownload, ShieldCheck } from 'lucide-react'
import { useConsole, useQuery } from './api'
import { Badge, Fields, State, num, time } from './ui'
import { Stat } from './Overview'
import './traffic.css'

type RangeKey = '24h' | '72h' | '7d'
type ChartMetric = 'gib' | 'cost'
type DetailTab = 'hours' | 'endpoints' | 'clients'

type Pricing = {
  currency: string
  ecs_cny_per_gib: number
  cdn_cny_per_gib: number
  tls_overhead_factor: number
  daily_budget_cny: number
  reference_balance_cny: number
}

type StatusCounts = {'2xx': number; '3xx': number; '4xx': number; '5xx': number}
type CodeCounts = {'304': number; '406': number; '410': number; '426': number; '429': number}

type HourRow = {
  ts: number
  nginx_bytes: number
  ecs_tx_bytes: number | null
  ecs_rx_bytes: number | null
  ecs_samples: number
  ecs_mode?: string | null
  ecs_seconds?: number | null
  legacy_task_410?: number | null
  billable_bytes: number
  billable_source: 'ecs_nic' | 'nginx_estimated' | 'mixed_partial_nic' | 'no_data' | string
  ecs_cost_cny: number
  cdn_est_bytes: number
  cdn_est_cost_cny: number
  cdn_saved_cny: number
  requests: number
  status: StatusCounts
  codes: CodeCounts
  vi_302: number
  vi_304: number
  top_endpoint: {path: string; bytes: number} | null
}

type EndpointRow = {
  path: string
  bytes: number
  share_pct: number
  est_cost_cny: number
  requests: number
  avg_bytes: number
  s2xx: number
  s3xx: number
  s4xx: number
  s5xx: number
}

type ClientRow = {
  ip: string
  ua: string
  bytes: number
  share_pct: number
  est_cost_cny: number
  requests: number
  blocked: number
}

type CalendarBucket = {
  date?: string
  hours: number
  billable_bytes: number
  nginx_bytes: number
  ecs_cost_cny: number
  cdn_est_cost_cny: number
  total_cost_cny: number
  cdn_saved_cny: number
  requests: number
}

type TrafficPayload = {
  available: boolean
  reason?: string
  message?: string
  range: RangeKey
  generated_at: number
  collected_at?: number
  stale_seconds?: number
  host?: string
  iface?: string
  pricing?: Pricing
  summary?: {
    start_ts?: number
    observed_seconds?: number
    observed_hours?: number
    vi_get_302?: number | null
    vi_unpriced?: number
    legacy_task_410?: number | null
    billable_bytes: number
    nginx_bytes: number
    ecs_tx_bytes: number
    ecs_rx_bytes: number
    ecs_nic_hours: number
    ecs_cost_cny: number
    cdn_est_bytes: number
    cdn_est_cost_cny: number
    total_cost_cny: number
    cdn_saved_cny: number
    requests: number
    status: StatusCounts
    codes: CodeCounts
    vi_302: number
    vi_304: number
    avg_hourly_bytes: number
    avg_hourly_cost_cny: number | null
    projected_daily_bytes: number
    projected_daily_cost_cny: number | null
    projected_monthly_cost_cny: number | null
    prepaid_runway_days: number | null
    peak_hour: {ts: number; billable_bytes: number; ecs_cost_cny: number; total_cost_cny?: number} | null
    last_full_hour: {
      total_cost_cny?: number | null
      ts: number; billable_bytes: number; nginx_bytes: number; ecs_cost_cny: number; requests: number; billable_source: string
    }
    current_hour: {
      ts: number; elapsed_seconds: number; billable_bytes: number; nginx_bytes: number; ecs_cost_cny: number
      requests: number; billable_source: string; run_rate_hourly_bytes: number; run_rate_daily_bytes: number; run_rate_daily_cost_cny: number | null
    }
  }
  calendar?: {
    today_cst: CalendarBucket
    yesterday_cst: CalendarBucket
    last_7d: CalendarBucket
    comparison_cst?: {hours:number; today:CalendarBucket; yesterday:CalendarBucket}
  }
  hours: HourRow[]
  endpoints: EndpointRow[]
  clients: ClientRow[]
}

const GIB = 1024 ** 3
const MIB = 1024 ** 2
const rangeLabels: Record<RangeKey, string> = {'24h': '24 小时', '72h': '72 小时', '7d': '7 天'}
const sourceLabels: Record<string, {label: string; tone: 'green' | 'blue' | 'amber' | 'gray'}> = {
  ecs_nic: {label: '网卡采样', tone: 'blue'},
  mixed_partial_nic: {label: '部分网卡', tone: 'blue'},
  nginx_estimated: {label: 'Nginx 估算', tone: 'amber'},
  no_data: {label: '无记录', tone: 'gray'},
}

function sourceOf(row: HourRow) {
  if (row.billable_source === 'ecs_nic' && row.ecs_mode === 'public_iptables') {
    return {label:'整机公网', tone:'green' as const}
  }
  return sourceLabels[row.billable_source] || sourceLabels.no_data
}

function change(current: number, previous: number) {
  if (!previous) return '—'
  const pct = (current / previous - 1) * 100
  return (pct > 0 ? '+' : '') + pct.toFixed(1) + '%'
}

function fmtBytes(n?: number | null): string {
  if (n == null || !Number.isFinite(n)) return '—'
  if (n >= GIB) return (n / GIB).toFixed(2) + ' GiB'
  if (n >= MIB) return (n / MIB).toFixed(1) + ' MiB'
  if (n >= 1024) return (n / 1024).toFixed(1) + ' KiB'
  return Math.round(n) + ' B'
}

function fmtCny(n?: number | null, digits = 2): string {
  if (n == null || !Number.isFinite(n)) return '—'
  return '¥' + n.toFixed(digits)
}

function fmtHourShort(ts: number, range: RangeKey): string {
  const s = time(ts) // YYYY/MM/DD HH:MM:SS
  return range === '24h' ? s.slice(11, 16) : s.slice(5, 16)
}

function fmtHourRange(ts: number): string {
  const start = time(ts).slice(5, 16)
  const end = time(ts + 3600).slice(11, 16)
  return `${start}–${end}`
}

function niceStep(peak: number): number {
  const safe = Math.max(0.04, peak)
  const raw = safe / 4
  const mag = 10 ** Math.floor(Math.log10(raw))
  const norm = raw / mag
  const step = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 5 ? 5 : 10
  return step * mag
}

function HourlyChart({rows, range, metric}: {rows: HourRow[]; range: RangeKey; metric: ChartMetric}) {
  const [focus, setFocus] = useState<number | null>(null)
  const count = rows.length
  if (count < 2) return <div className="query-state">暂无足够的小时采样点</div>

  const primary = rows.map(r => metric === 'gib' ? r.billable_bytes / GIB : r.ecs_cost_cny + r.cdn_est_cost_cny)
  const secondary = rows.map(r => metric === 'gib' ? r.nginx_bytes / GIB : r.ecs_cost_cny)
  const peak = Math.max(0.04, ...primary, ...secondary)
  const step = niceStep(peak)
  const x = (i: number) => (600 * i) / (count - 1)
  const y = (v: number) => 192 - Math.min(192, (v * 48) / step)
  const tickText = (v: number) => metric === 'gib'
    ? (step < 0.1 ? v.toFixed(2) : v.toFixed(1))
    : ('¥' + (step < 0.1 ? v.toFixed(2) : v.toFixed(1)))

  function buildPath(values: number[], area = false): string {
    let path = ''
    let start = 0
    rows.forEach((row,i)=>{
      if (row.billable_source==='no_data') return
      const first = !i || rows[i-1].billable_source==='no_data'
      if (first) start=i
      path += (first?'M':'L') + x(i).toFixed(2) + ',' + y(values[i]).toFixed(2)
      if (area && (i===count-1 || rows[i+1].billable_source==='no_data')) {
        path += 'V192H' + x(start).toFixed(2) + 'Z'
      }
    })
    return path
  }

  const idx = focus == null ? null : Math.min(count - 1, Math.max(0, focus))
  const active = idx == null ? null : rows[idx]
  const activeBlocked = active ? active.codes['406'] + active.codes['410'] + active.codes['426'] + active.codes['429'] : 0
  const xTicks = Array.from({length: 6}, (_, i) => Math.round((i * (count - 1)) / 5))

  return <div className="chart-area">
    <div className="legend">
      <span><i/>{metric === 'gib' ? 'ECS 计费出网 (GiB)' : '预估总费用 (¥，含 CDN)'}</span>
      <span><i/>{metric === 'gib' ? '主站响应正文 (GiB)' : 'ECS 预估费用 (¥)'}</span>
    </div>
    <div
      className="plot"
      onPointerMove={e => {
        const box = e.currentTarget.getBoundingClientRect()
        setFocus(Math.max(0, Math.min(count - 1, Math.round(((e.clientX - box.left) / box.width) * (count - 1)))))
      }}
      onPointerLeave={() => setFocus(null)}
      tabIndex={0}
      role="group"
      aria-label="小时级流量与计费趋势，使用左右方向键查看各小时"
      onBlur={() => setFocus(null)}
      onKeyDown={e => {
        if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
          e.preventDefault()
          setFocus(idx === null ? count - 1 : Math.max(0, Math.min(count - 1, idx + (e.key === 'ArrowRight' ? 1 : -1))))
        }
      }}
    >
      {[0, 1, 2, 3, 4].map(n => <span key={n} className="tick" style={{bottom: n * 25 + '%'}}>{tickText(n * step)}</span>)}
      {xTicks.map(i => <span key={i} className="xtick" style={{left: (x(i) / 6) + '%'}}>{fmtHourShort(rows[i].ts, range)}</span>)}
      <svg viewBox="0 0 600 192" preserveAspectRatio="none" aria-hidden="true">
        <defs>
          <linearGradient id="trafficArea" x1="0" x2="0" y1="0" y2="1">
            <stop stopColor="#6156ed" stopOpacity=".22"/>
            <stop offset="1" stopColor="#6156ed" stopOpacity=".015"/>
          </linearGradient>
        </defs>
        <path d={buildPath(primary,true)} fill="url(#trafficArea)"/>
        <path d={buildPath(primary)} stroke="#6156ed" strokeWidth="2.3" fill="none" vectorEffect="non-scaling-stroke"/>
        <path d={buildPath(secondary)} stroke="#12b497" strokeWidth="2.1" fill="none" vectorEffect="non-scaling-stroke"/>
      </svg>
      {active && idx !== null && <div className="guide" style={{left: (x(idx) / 6) + '%'}}>
        <div role="status" className={'tooltip' + (idx > count / 2 ? ' flip' : '')}>
          <div><b>{fmtHourRange(active.ts)}</b> · {sourceOf(active).label}</div>
          {active.billable_source!=='no_data' && <>
          <div>ECS {fmtBytes(active.billable_bytes)}　主站正文 {fmtBytes(active.nginx_bytes)}</div>
          <div>ECS 费用 {fmtCny(active.ecs_cost_cny, 3)}{active.cdn_est_cost_cny > 0 ? ` · CDN ${fmtCny(active.cdn_est_cost_cny, 3)}` : ''}</div>
          <div>请求 {num(active.requests)} · 拦截 {num(activeBlocked)} · 5xx {num(active.status['5xx'])}</div>
          </>}
        </div>
        {active.billable_source!=='no_data' && <>
          <b style={{top: (y(primary[idx]) / 1.92) + '%', background: '#6156ed'}}/>
          <b style={{top: (y(secondary[idx]) / 1.92) + '%', background: '#12b497'}}/>
        </>}
      </div>}
    </div>
  </div>
}

export default function Traffic() {
  const {isAdmin} = useConsole()
  const [range, setRange] = useState<RangeKey>('24h')
  const [metric, setMetric] = useState<ChartMetric>('gib')
  const [tab, setTab] = useState<DetailTab>('hours')

  const query = useQuery<TrafficPayload>(isAdmin ? '/api/v1/console/traffic?range=' + range : null)
  if (!isAdmin) return null

  const data = query.data
  if (!data) return <section className="panel"><State {...query} retry={query.reload}/></section>

  if (!data.available || !data.summary || !data.pricing || !data.calendar) {
    return <section className="panel">
      <div className="panel-head"><h2>流量与计费采集未就绪</h2><Badge tone="amber">仅管理员可见</Badge></div>
      <div className="traffic-empty-box">
        <p>{data.message || '尚未检测到宿主机生成的小时级流量快照文件。'}</p>
        <p>请在生产宿主机部署并启用 <code>ops/traffic_billing_collector.py</code> 与 <code>goldbach-traffic-billing.timer</code>，快照将自动写入容器挂载目录 <code>$STATE_DIRECTORY/traffic-billing-hourly.json</code>。</p>
      </div>
    </section>
  }

  const s = data.summary
  const p = data.pricing
  const cal = data.calendar
  const blockedTotal = s.codes['406'] + s.codes['410'] + s.codes['426'] + s.codes['429']
  const comp = cal.comparison_cst
  const comparable = comp && comp.hours > 0 && comp.today.hours===comp.hours && comp.yesterday.hours===comp.hours
  const observed = s.observed_hours ?? data.hours.filter(h=>h.billable_source!=='no_data').length
  const mixed = data.hours.filter(h=>h.billable_source==='mixed_partial_nic').length
  const partial = observed < data.hours.length || !!s.vi_unpriced
  const hasCdnEstimate = observed && (!s.vi_unpriced || s.cdn_est_bytes>0)
  const overBudget = s.projected_daily_cost_cny != null && s.projected_daily_cost_cny > p.daily_budget_cny
  const start = s.start_ts ?? data.hours[0]?.ts
  const prevCost = s.last_full_hour.total_cost_cny === undefined ? s.last_full_hour.ecs_cost_cny : s.last_full_hour.total_cost_cny
  const staleMin = Math.floor((data.stale_seconds || 0) / 60)
  const reverseHours = [...data.hours].reverse()

  return <div className="stack traffic op">
    {(data.stale_seconds || 0) > 300 && <div className="panel traffic-banner" role="status">
      <AlertTriangle/>
      <span>采集快照已超过 {staleMin} 分钟未更新（最近采集：{time(data.collected_at)}），请检查宿主机 <code>goldbach-traffic-billing.timer</code>。</span>
    </div>}

    <div className="traffic-scope">
      <b>北京时间 {time(start).slice(5,16)} 至 {time(data.collected_at).slice(5)}</b>
      <span>{observed} / {data.hours.length} 个小时段有记录
        {s.observed_seconds!=null && ' · 覆盖 '+(s.observed_seconds/3600).toFixed(2)+' 小时'} · 末段未结束</span>
    </div>
    {partial && <div className="panel traffic-banner" role="status"><AlertTriangle/><span>
      {observed<data.hours.length && '缺少 '+num(data.hours.length-observed)+' 个时段，日耗仅按有记录的时长折算。'}
      {!!s.vi_unpriced && '有 '+num(s.vi_unpriced)+' 次跳转缺少对应版本大小，未计入 CDN 估算。'}
    </span></div>}
    <div className="stats">
      <Stat icon={Coins} label="区间预估总费用" value={fmtCny(observed?s.total_cost_cny:null)}
        foot={<>ECS {fmtCny(observed?s.ecs_cost_cny:null)} · CDN {fmtCny(hasCdnEstimate?s.cdn_est_cost_cny:null)}</>}
        color={overBudget ? 3 : 0}/>
      <Stat icon={HardDriveDownload} label="ECS 计费出网" value={fmtBytes(observed?s.billable_bytes:null)}
        foot={<>主站正文 {fmtBytes(observed?s.nginx_bytes:null)} · 网卡采样 {s.ecs_nic_hours} 段</>} color={2}/>
      <Stat icon={Gauge} label="区间折算日耗" value={fmtCny(s.projected_daily_cost_cny)}
        foot={<>含 CDN · 当前小时折算 {fmtCny(s.current_hour.run_rate_daily_cost_cny)}/天</>}
        color={overBudget ? 3 : 1}/>
      <Stat icon={ShieldCheck} label="主站请求数" value={observed?num(s.requests):'—'}
        foot={<>旧任务列表 410 {observed && s.legacy_task_410!=null?num(s.legacy_task_410):'—'} · 429 {observed?num(s.codes['429']):'—'}</>}
        color={1}/>
    </div>

    <div className="overview-row">
      <section className="panel chart-panel">
        <div className="panel-head">
          <h2>小时级流量与计费趋势</h2>
          <div className="traffic-controls">
            <div className="segmented" role="group" aria-label="图表指标">
              <button type="button" aria-pressed={metric === 'gib'} onClick={() => setMetric('gib')}>流量 GiB</button>
              <button type="button" aria-pressed={metric === 'cost'} onClick={() => setMetric('cost')}>计费 ¥</button>
            </div>
            <div className="segmented" role="group" aria-label="时间区间">
              {(['24h', '72h', '7d'] as RangeKey[]).map(k =>
                <button key={k} type="button" aria-pressed={k === range} onClick={() => setRange(k)}>{rangeLabels[k]}</button>
              )}
            </div>
          </div>
        </div>
        <HourlyChart rows={data.hours} range={range} metric={metric}/>
        <div className="traffic-compare">
          <b>主站同期对比{comp && comp.hours>0 && ' · 北京 00:00–'+String(comp.hours).padStart(2,'0')+':00'}</b>
          {comparable ? <div className="traffic-compare-grid">
            <div>响应正文 <b>{change(comp.today.nginx_bytes,comp.yesterday.nginx_bytes)}</b>
              <small>昨日 {fmtBytes(comp.yesterday.nginx_bytes)} → 今日 {fmtBytes(comp.today.nginx_bytes)}</small></div>
            <div>请求数 <b>{change(comp.today.requests,comp.yesterday.requests)}</b>
              <small>昨日 {num(comp.yesterday.requests)} → 今日 {num(comp.today.requests)}</small></div>
          </div> : <small>等待今天和昨天的完整小时样本。</small>}
          <small>整机出网包含同机服务及中转，与主站正文有重叠。网卡采样 {s.ecs_nic_hours} 段、部分采样 {mixed} 段、正文估算 {observed-s.ecs_nic_hours-mixed} 段。</small>
          <small>区间 CDN 估算 {fmtBytes(hasCdnEstimate?s.cdn_est_bytes:null)} · {s.vi_get_302==null?'旧快照缺少请求方法':num(s.vi_get_302)+' 次 GET 跳转'}。按当时文件大小估算完整下载，实际下载量以 CDN 账单为准。</small>
          <small>区间 406、410、426、429 合计 {observed?num(blockedTotal):'—'} 次，其中全部 410 共 {observed?num(s.codes['410']):'—'} 次。</small>
        </div>
      </section>

      <section className="panel">
        <div className="panel-head">
          <h2>费用估算（北京时间）</h2>
          <Badge tone={overBudget || partial ? 'amber' : 'green'}>{s.projected_daily_cost_cny==null?'暂无预测':overBudget?'超出日警戒线':partial?'部分数据':'预算内'}</Badge>
        </div>
        <div className="traffic-ledger">
          <div className="traffic-cal">
            <div className="traffic-cal-row">
              <div><div>今日累计</div><small>{cal.today_cst.date} · 记录 {cal.today_cst.hours} 段 · {num(cal.today_cst.requests)} 次请求</small></div>
              <div><b>{fmtCny(cal.today_cst.hours?cal.today_cst.total_cost_cny:null)}</b><div className="traffic-cal-sub">{fmtBytes(cal.today_cst.hours?cal.today_cst.billable_bytes:null)}</div></div>
            </div>
            <div className="traffic-cal-row">
              <div><div>昨日累计</div><small>{cal.yesterday_cst.date} · {cal.yesterday_cst.hours}/24 段 · {num(cal.yesterday_cst.requests)} 次请求</small></div>
              <div><b>{fmtCny(cal.yesterday_cst.hours?cal.yesterday_cst.total_cost_cny:null)}</b><div className="traffic-cal-sub">{fmtBytes(cal.yesterday_cst.hours?cal.yesterday_cst.billable_bytes:null)}</div></div>
            </div>
            <div className="traffic-cal-row">
              <div><div>近 7 天累计</div><small>{cal.last_7d.hours}/168 段 · {num(cal.last_7d.requests)} 次请求</small></div>
              <div><b>{fmtCny(cal.last_7d.hours?cal.last_7d.total_cost_cny:null)}</b><div className="traffic-cal-sub">{fmtBytes(cal.last_7d.hours?cal.last_7d.billable_bytes:null)}</div></div>
            </div>
          </div>
          <div className="traffic-meta">
            <Fields items={[
              ['ECS / CDN 单价', `${fmtCny(p.ecs_cny_per_gib)} / ${fmtCny(p.cdn_cny_per_gib)} 每 GiB`],
              ['30 天预估 / 预算线', `${fmtCny(s.projected_monthly_cost_cny)}/月 · 日警戒 ${fmtCny(p.daily_budget_cny)}`],
              ['参考余额续航', s.prepaid_runway_days != null ? `${fmtCny(p.reference_balance_cny, 0)} 约可撑 ${s.prepaid_runway_days} 天` : '—'],
              ['上个整点小时',fmtCny(prevCost,3)],
              ['费用峰值小时', s.peak_hour ? `${fmtHourRange(s.peak_hour.ts)} (${fmtBytes(s.peak_hour.billable_bytes)} · ${fmtCny(s.peak_hour.total_cost_cny ?? s.peak_hour.ecs_cost_cny)})` : '—'],
              ['采集主机与网卡', `${data.host || '—'} · ${data.iface || 'eth0'}`],
              ['最近采集时间', time(data.collected_at)],
            ]}/>
          </div>
        </div>
      </section>
    </div>

    <section className="panel">
      <div className="panel-head traffic-tabs">
        <h2>{tab === 'hours' ? '逐小时明细（北京时间倒序）' : tab === 'endpoints' ? 'Top 耗流接口（按区间汇总）' : 'Top 耗流来源 IP（管理员排查视图）'}</h2>
        <div className="segmented" role="group" aria-label="明细视图">
          <button type="button" aria-pressed={tab === 'hours'} onClick={() => setTab('hours')}>小时明细 ({data.hours.length})</button>
          <button type="button" aria-pressed={tab === 'endpoints'} onClick={() => setTab('endpoints')}>Top 接口 ({data.endpoints.length})</button>
          <button type="button" aria-pressed={tab === 'clients'} onClick={() => setTab('clients')}>Top 来源 IP ({data.clients.length})</button>
        </div>
      </div>

      {tab !== 'hours' && <div className="traffic-note">按每小时高流量样本汇总，可能漏掉未入榜记录。占比以主站响应正文为分母，参考费用按正文 × {p.tls_overhead_factor} × ECS 单价估算，无法据此分摊整机账单。</div>}
      {tab === 'hours' && <div className="table-wrap"><table aria-label="小时级流量与计费明细">
        <thead><tr>
          <th>北京时间时段</th><th>计费口径</th><th>计费出网</th><th>主站正文</th><th>预估费用</th>
          <th>请求数</th><th>304</th><th>旧列表 410</th><th>406 / 410 / 426 / 429</th><th>5xx</th><th>该小时 Top 接口</th>
        </tr></thead>
        <tbody>{reverseHours.map(h => {
          const meta = sourceOf(h)
          if (h.billable_source==='no_data') return <tr key={h.ts}>
            <td className="mono traffic-num">{fmtHourRange(h.ts)}</td><td colSpan={10}>无记录</td>
          </tr>
          return <tr key={h.ts}>
            <td className="mono traffic-num">{fmtHourRange(h.ts)}</td>
            <td><Badge tone={meta.tone}>{meta.label}</Badge></td>
            <td className="traffic-num"><b>{fmtBytes(h.billable_bytes)}</b></td>
            <td className="traffic-num">{fmtBytes(h.nginx_bytes)}</td>
            <td className="traffic-num"><b>{fmtCny(h.ecs_cost_cny + h.cdn_est_cost_cny, 3)}</b></td>
            <td className="traffic-num">{num(h.requests)}</td>
            <td className="traffic-num">{num(h.codes['304'])}</td>
            <td className="traffic-num">{h.legacy_task_410==null?'—':num(h.legacy_task_410)}</td>
            <td className="traffic-num">{[h.codes['406'],h.codes['410'],h.codes['426'],h.codes['429']].map(num).join(' / ')}</td>
            <td className="traffic-num">{h.status['5xx'] ? <Badge tone="red">{num(h.status['5xx'])}</Badge> : '0'}</td>
            <td className="mono traffic-path" title={h.top_endpoint?.path || ''}>{h.top_endpoint ? `${h.top_endpoint.path} (${fmtBytes(h.top_endpoint.bytes)})` : '—'}</td>
          </tr>
        })}</tbody>
      </table></div>}

      {tab === 'endpoints' && <div className="table-wrap"><table aria-label="Top 耗流接口">
        <thead><tr>
          <th>接口路径</th><th>主站正文</th><th>占比</th><th>正文参考费用</th><th>请求数</th><th>均包大小</th><th>2xx / 3xx / 4xx / 5xx</th>
        </tr></thead>
        <tbody>{data.endpoints.map(ep => <tr key={ep.path}>
          <td className="mono traffic-path" title={ep.path}>{ep.path}</td>
          <td className="traffic-num"><b>{fmtBytes(ep.bytes)}</b></td>
          <td><span className="traffic-share"><span className="traffic-share-bar"><i style={{width: Math.min(100, ep.share_pct) + '%'}}/></span>{ep.share_pct.toFixed(1)}%</span></td>
          <td className="traffic-num">{fmtCny(ep.est_cost_cny, 3)}</td>
          <td className="traffic-num">{num(ep.requests)}</td>
          <td className="traffic-num">{fmtBytes(ep.avg_bytes)}</td>
          <td className="mono traffic-num">{num(ep.s2xx)} / {num(ep.s3xx)} / {num(ep.s4xx)} / {ep.s5xx ? <Badge tone="red">{num(ep.s5xx)}</Badge> : '0'}</td>
        </tr>)}</tbody>
      </table></div>}

      {tab === 'clients' && <div className="table-wrap"><table aria-label="Top 耗流来源 IP">
        <thead><tr>
          <th>来源 IP</th><th>主站正文</th><th>占比</th><th>正文参考费用</th><th>请求数</th><th>拦截数</th><th>主要 User-Agent</th>
        </tr></thead>
        <tbody>{data.clients.map(cl => <tr key={cl.ip}>
          <td className="mono traffic-num">{cl.ip}</td>
          <td className="traffic-num"><b>{fmtBytes(cl.bytes)}</b></td>
          <td><span className="traffic-share"><span className="traffic-share-bar"><i style={{width: Math.min(100, cl.share_pct) + '%'}}/></span>{cl.share_pct.toFixed(1)}%</span></td>
          <td className="traffic-num">{fmtCny(cl.est_cost_cny, 3)}</td>
          <td className="traffic-num">{num(cl.requests)}</td>
          <td className="traffic-num">{cl.blocked ? <Badge tone="amber">{num(cl.blocked)}</Badge> : '0'}</td>
          <td className="traffic-ua" title={cl.ua}>{cl.ua || '—'}</td>
        </tr>)}</tbody>
      </table></div>}
    </section>

    <small className="muted">
      仅管理员可见 · 优先采用整机公网计数，历史网卡样本可能包含内网流量。无网卡采样时按主站正文 × {p.tls_overhead_factor} 折算 · 费用为按量估算值，最终以阿里云账单为准。
    </small>
  </div>
}
