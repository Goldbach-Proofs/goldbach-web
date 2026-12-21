import { useState, type ReactNode } from 'react'
import { Activity, ArrowUpRight, Boxes, CircleAlert, Clock3, Cpu, Database, Gauge, Layers, Network, Search, Server, Timer } from 'lucide-react'
import { useConsole, useQuery } from './api'
import { Badge, CopyButton, Details, Fields, Pager, State, num, time } from './ui'
import { Stat } from './Overview'
import './operations.css'

type Counts = Record<string, number>
type SlowTiming = {
  sum_ms: number; over_10s: number; over_60s: number; timed: number
  headers_ms: number; body_ms: number; handler_ms: number
}
type Latency = {count: number; sum_ms: number; avg_ms: number; buckets: Counts; slow?: SlowTiming}
type Active = {
  count:number; oldest_ms:number; over_1s:number; over_10s:number; over_60s:number
  headers:number; body:number; handler:number; response:number
}
export type Health = {
  status: string; environment?: string; active_slot?: string; site_revision?: string
  catalogue_revision?: string; proof_base_revision?: string; mode?: string; core_database?: string
  writes_enabled?: boolean; control_plane?: {ci_dispatch_mode: string}; ci_dispatch_mode?: string
}
type Metrics = {
  started_at: number; uptime_seconds: number
  requests: {total: number; by_class: Counts; by_status: Counts; by_route_group: Counts; errors_by_route_group?: Record<string, Counts>}
  latency_ms: Latency & {by_route_group?: Record<string, Latency>}
  errors: {client: number; server: number; total: number}
  db: {sqlite_errors: number; postgres_pool?: Counts}
  cache?: Counts
  gateway?: Counts
  inflight?: Record<string, Active>
  analytics_v2?: {enabled: boolean; queued_now: number; committed: number; overflow: number; sink_dropped: number}
  rate_limit?: {mode: string; auth_failures: number; limited_total: number}
}
const percent = (n: number, total: number) => total ? (100 * n / total).toFixed(1) + '%' : '—'
const revision = (value?: string) => value
  ? <span className="actions"><span className="mono" title={value}>{value.slice(0,12)}</span><CopyButton value={value}/></span> : '—'
const duration = (seconds: number) => {
  if (seconds < 60) return Math.floor(seconds) + ' 秒'
  const hours = Math.floor(seconds / 3600)
  if (hours >= 24) return Math.floor(hours / 24) + ' 天 ' + hours % 24 + ' 小时'
  const minutes = Math.floor(seconds / 60) % 60
  return hours ? hours + ' 时 ' + minutes + ' 分' : minutes + ' 分 ' + Math.floor(seconds) % 60 + ' 秒'
}
function Info({title,items,tag}: {title:string; items:[string,ReactNode][]; tag?:ReactNode}) {
  return <section className="panel">
    <div className="panel-head"><h2>{title}</h2>{tag}</div>
    <div className="padded"><Fields items={items}/></div>
  </section>
}

const labels:Record<string,string> = {
  v3_queued:'v3 排队中', v3_running:'v3 运行中',
  v4_ready:'待派发', v4_retry:'等待重试', v4_dispatched:'已派发', v4_running:'运行中',
  '<=10':'≤ 10 ms', '<=50':'10–50 ms', '<=200':'50–200 ms', '<=1000':'200–1,000 ms', '>1000':'> 1,000 ms',
  '1xx':'1xx 信息', '2xx':'2xx 成功', '3xx':'3xx 重定向', '4xx':'4xx 客户端', '5xx':'5xx 服务端', other:'其他',
}
export const routeLabels:Record<string,string> = {
  overview:'研究概览', tasks:'任务列表与搜索', task_detail:'任务详情', desk_write:'研究桌操作',
  console:'管理控制台', control_plane:'控制平面', ci_callback:'CI 回调', html:'网页', static:'静态文件',
  platform:'站点服务', graph:'依赖图', verdict:'裁决', ops:'运维', internal:'内部请求', other:'其他', unparsed:'解析中',
}
const stages = [['headers_ms','请求头'], ['body_ms','正文读取'], ['handler_ms','应用处理']] as const
function meanTime(ms:number, n:number) {
  if (!n) return '—'
  const value = ms/n
  return value < 1000 ? num(Math.round(value))+' ms' : num(Number((value/1000).toFixed(2)))+' s'
}
function SlowRoutes({rows}: {rows:[string, Latency][]}) {
  const slowRows = rows.flatMap(([group,row])=>row.slow && row.buckets['>1000']
    ? [{group,n:row.buckets['>1000'],slow:row.slow}] : []).sort((a,b)=>b.slow.sum_ms-a.slow.sum_ms)
  return <>
    <div className="table-wrap"><table className="op-stages" aria-label="慢请求分段耗时">
      <thead><tr><th>请求类型</th><th>超过 1 秒</th><th>超过 10 秒</th><th>超过 60 秒</th><th>平均耗时</th>
        <th>分段样本</th><th>耗时分布</th>
        {stages.map(([key,label])=><th key={key}><i className={'op-dot '+key}/>{label}</th>)}
      </tr></thead>
      <tbody>{slowRows.map(({group,n,slow})=>{
        const total = slow.headers_ms+slow.body_ms+slow.handler_ms
        return <tr key={group}>
          <td>{routeLabels[group] || group}</td><td>{num(n)}</td><td>{num(slow.over_10s)}</td>
          <td>{slow.over_60s ? <Badge tone="red">{num(slow.over_60s)}</Badge> : '0'}</td>
          <td><b>{meanTime(slow.sum_ms,n)}</b></td><td>{num(slow.timed)} / {num(n)}</td>
          <td>{slow.timed && total ? <div className="op-stage-bar" aria-hidden="true">
            {stages.map(([key])=><i key={key} className={key} style={{flex:slow[key]}}/>)}
          </div> : '—'}</td>
          {stages.map(([key])=><td key={key}>{meanTime(slow[key],slow.timed)}</td>)}
        </tr>
      })}</tbody>
    </table></div>
    <p className="op-stage-note muted">各阶段为分段样本的平均值。请求头包括等待请求行的时间，应用处理含锁和数据库等待。网关排队与响应传输另计。</p>
  </>
}
function ActiveRoutes({rows,at}: {rows:[string,Active][]; at:number}) {
  return <>
    {rows.length ? <div className="table-wrap"><table className="op-stages" aria-label="处理中的请求">
      <thead><tr><th>请求类型</th><th>最长持续</th><th>总数</th><th>超过 1 秒</th><th>超过 10 秒</th>
        <th>超过 60 秒</th><th>读取请求头</th><th>读取正文</th><th>应用处理</th><th>返回响应</th></tr></thead>
      <tbody>{rows.map(([group,r])=><tr key={group}>
        <td>{routeLabels[group] || group}</td>
        <td><Badge tone={r.over_60s ? 'red' : r.over_10s ? 'amber' : 'blue'}>{meanTime(r.oldest_ms,1)}</Badge></td>
        <td><b>{num(r.count)}</b></td><td>{num(r.over_1s)}</td><td>{num(r.over_10s)}</td><td>{num(r.over_60s)}</td>
        <td>{num(r.headers)}</td><td>{num(r.body)}</td><td>{num(r.handler)}</td><td>{num(r.response)}</td>
      </tr>)}</tbody>
    </table></div> : <div className="padded muted">采样时没有正在处理的请求。</div>}
    <p className="op-stage-note muted">采样于 {time(at)}，按北京时间显示。持续时间从读取请求行开始，包含返回响应的时间。刷新数据可查看最新状态。</p>
  </>
}
function RouteTimes({metrics:m}: {metrics:Metrics}) {
  const [view,setView] = useState<'all'|'slow'|'active'>('all')
  const errors = m.requests.errors_by_route_group
  const rows = Object.entries(m.latency_ms.by_route_group || {}).filter(([key,v])=>v.count || errors?.[key]?.['4xx'] || errors?.[key]?.['5xx'])
    .sort(([,a],[,b])=>b.sum_ms-a.sum_ms)
  const active = Object.entries(m.inflight || {}).sort(([,a],[,b])=>b.oldest_ms-a.oldest_ms)
  const activeCount = active.reduce((sum,[,v])=>sum+v.count,0)
  if (!rows.length && !activeCount) return null
  const slowCount = rows.reduce((sum,[,v])=>sum+(v.slow ? v.buckets['>1000'] || 0 : 0),0)
  const showActive = !!m.inflight && (view==='active' || !rows.length)
  const showSlow = view==='slow' && slowCount>0
  return <section className="panel">
    <div className="panel-head">
      <div className="op-tags"><h2>各类请求耗时</h2><small className="muted">{showActive
        ? '本次采样，按最长持续时间排序' : '进程启动以来，按累计耗时排序'}</small></div>
      {!!rows.length && (slowCount>0 || m.inflight) && <div className="segmented" role="group" aria-label="耗时范围">
        <button aria-pressed={!showSlow && !showActive} onClick={()=>setView('all')}>全部请求</button>
        {slowCount>0 && <button aria-pressed={showSlow} onClick={()=>setView('slow')}>慢请求 · {num(slowCount)}</button>}
        {m.inflight && <button aria-pressed={showActive} onClick={()=>setView('active')}>处理中 · {num(activeCount)}</button>}
      </div>}
    </div>
    {showActive ? <ActiveRoutes rows={active} at={m.started_at+m.uptime_seconds}/> :
      showSlow ? <SlowRoutes rows={rows}/> : <div className="table-wrap"><table aria-label="各类请求耗时">
      <thead><tr><th>请求类型</th><th>采样数</th><th>平均耗时</th><th>超过 200 ms</th><th>超过 1 秒</th><th>累计耗时</th>
        {errors && <><th>4xx</th><th>其中 429</th><th>5xx</th></>}
      </tr></thead>
      <tbody>{rows.map(([group, row])=>{
        const long = row.buckets['>1000'] || 0
        const err = errors?.[group]
        return <tr key={group}>
          <td>{routeLabels[group] || group}</td><td>{num(row.count)}</td><td>{row.count ? num(row.avg_ms)+' ms' : '—'}</td>
          <td>{percent((row.buckets['<=1000'] || 0)+long,row.count)}</td>
          <td>{row.count ? num(long)+' 次' : '—'}</td><td>{row.count ? num(row.sum_ms/1000)+' s' : '—'}</td>
          {errors && <>
            <td>{err ? num(err['4xx']) : '—'}</td><td>{err ? num(err['429']) : '—'}</td>
            <td>{err ? err['5xx'] ? <Badge tone="red">{num(err['5xx'])}</Badge> : '0' : '—'}</td>
          </>}
        </tr>
      })}</tbody>
    </table></div>}
  </section>
}
function Bars({title, data, total, unit='次'}: {title:string; data:Counts; total:number; unit?:string}) {
  return <section className="panel"><div className="panel-head"><h2>{title}</h2><small className="muted">{num(total)} {unit}</small></div>
    <div className="op-bars padded">{Object.entries(data).filter(([key,n])=>n || key!=='other').map(([key,n])=>
      <div className="op-bar" key={key}><span>{labels[key] || key}</span>
        <div><i className={'op-k'+key} style={{width: (total ? n*100/total : 0)+'%'}}/></div>
        <b>{num(n)}</b><span className="muted">{percent(n,total)}</span>
      </div>)}</div>
  </section>
}

function gatewayLoad(g: Counts, previous?: Counts) {
  const fields = ['uptime_seconds','busy_ms','pending_ms','saturated_ms','started','cancelled','rejected','wait_ms','over_1s']
  if (!(g.workers > 0) || fields.some(k=>!Number.isFinite(g[k]) || g[k]<0)) return
  if (previous && (g.workers !== previous.workers || fields.some(k=>!Number.isFinite(previous[k]) || g[k]<previous[k]))) return
  const delta = (key:string) => g[key] - (previous?.[key] ?? 0)
  const elapsed = delta('uptime_seconds') * 1000
  const busy = delta('busy_ms'), full = delta('saturated_ms')
  if (elapsed<=0 || full>elapsed+.01 || busy>g.workers*elapsed+.01 || busy+.01<g.workers*(full-.01)) return
  return {
    elapsed, full, waiting: delta('pending_ms')/elapsed,
    utilization: Math.min(1,busy/(elapsed*g.workers)), saturated: Math.min(1,full/elapsed),
  }
}

function GatewayLoad({gateway:g}: {gateway: Counts}) {
  // Keep only the last two successful samples. Navigating away or replacing
  // the application process starts a new series without an extra request.
  const [pair, setPair] = useState<{latest:Counts; prior?:Counts}>({latest:g})
  if (pair.latest !== g) setPair({latest:g, prior:pair.latest})
  const total = gatewayLoad(g)
  if (!total) return null
  const recent = pair.prior && gatewayLoad(g,pair.prior)
  const row = (label:string, load:NonNullable<typeof total>) => <tr>
    <td>{label}</td>
    <td>{load.elapsed >= 60000 ? duration(load.elapsed/1000) : meanTime(load.elapsed,1)}</td>
    <td><div className="op-load"><div><i style={{width:percent(load.utilization,1)}}/></div>{percent(load.utilization,1)}</div></td>
    <td>{num(load.waiting)}</td>
    <td>{meanTime(load.full,1)}</td>
    <td><div className="op-load full"><div><i style={{width:percent(load.saturated,1)}}/></div>{percent(load.saturated,1)}</div></td>
  </tr>
  return <>
    <div className="table-wrap"><table aria-label="网关负载">
      <thead><tr><th>统计区间</th><th>时长</th><th>线程利用率</th><th>平均等待连接数</th><th>满载时长</th><th>满载占比</th></tr></thead>
      <tbody>{recent && row('上次刷新后',recent)}{row('网关启动以来',total)}</tbody>
    </table></div>
    <p className="muted op-stage-note">满载表示全部工作线程同时忙碌。等待连接数包含路由检查和排队中的连接。</p>
  </>
}

function GatewayStats({gateway:g}: {gateway:Counts}) {
  return <section className="panel">
    <div className="panel-head"><h2>{g.busy_ms == null ? '网关连接' : '网关连接与负载'}</h2>
      <small className="muted">按当前槽位的连接统计，过载拒绝发生在应用接收请求前</small>
    </div>
    <div className="table-wrap"><table aria-label="网关连接">
      <thead><tr><th>忙碌线程</th><th>等待分派</th><th>已分派</th><th>平均等待</th><th>最长等待</th>
        <th>等待超过 1 秒</th><th>过载拒绝</th><th>关闭时取消</th></tr></thead>
      <tbody><tr><td>{num(g.busy)} / {num(g.workers)}</td><td>{num(g.pending)}</td><td>{num(g.started)}</td>
        <td>{g.started ? num(g.wait_ms/g.started)+' ms' : '—'}</td><td>{g.started ? meanTime(g.max_wait_ms,1) : '—'}</td>
        <td>{num(g.over_1s)}</td><td>{g.rejected ? <Badge tone="red">{num(g.rejected)}</Badge> : '0'}</td>
        <td>{num(g.cancelled)}</td>
      </tr></tbody>
    </table></div>
    <GatewayLoad gateway={g}/>
  </section>
}

function SnapshotTimes({cache: c}: {cache: Counts}) {
  if (c.snapshot_foreground_builds == null) return null
  const fg = c.snapshot_foreground_builds
  const rows = [
    {name:'前台请求', n:fg, slot:c.snapshot_foreground_slot_ms, build:c.snapshot_foreground_build_ms},
    {name:'后台预热', n:c.snapshot_builds-fg, slot:c.snapshot_slot_ms-c.snapshot_foreground_slot_ms,
      build:c.snapshot_build_ms-c.snapshot_foreground_build_ms},
  ]
  return <section className="panel">
    <div className="panel-head"><h2>研究桌快照</h2>
      <small className="muted">命中 {num(c.snapshot_hits)} 次，其中 {num(c.snapshot_stale_hits)} 次使用待更新快照</small>
    </div>
    <div className="table-wrap"><table aria-label="研究桌快照">
      <thead><tr><th>构建来源</th><th>构建次数</th><th>平均构建耗时</th><th>累计等待构建槽</th><th>累计构建耗时</th></tr></thead>
      <tbody>{rows.map(r=><tr key={r.name}>
        <td>{r.name}</td><td>{num(r.n)}</td><td>{r.n ? num(r.build/r.n)+' ms' : '—'}</td>
        <td>{num(r.slot/1000)} s</td><td>{num(r.build/1000)} s</td>
      </tr>)}</tbody>
    </table></div>
    <div className="padded muted">前台等待桌锁共 {num(c.snapshot_lock_ms/1000)} s，后台排队共 {num(c.snapshot_background_wait_ms/1000)} s，跳过重复构建 {num(c.snapshot_refresh_skips)} 次。</div>
  </section>
}

const manuals = 'https://github.com/Goldbach-Proofs/goldbach-web/blob/dev/docs/'
function Tools() {
  const {isAdmin} = useConsole()
  const links = [['CI 监控','https://monitor.goldbach.tech/'],['主机监控','https://beszel.goldbach.tech/'],['版本对比','/versions']]
  if (isAdmin) links.push(['运营核查','#records'],['三库管理',manuals+'sqlite-3db-admin.md'],['维护手册',manuals+'phase1-maintenance.md'],['恢复手册',manuals+'phase1-recovery.md'],['宿主机运维','https://github.com/Goldbach-Proofs/goldbach-web/blob/dev/ops/compose/GB_ADMIN.md'])
  return <section className="panel op-tools">
    <h2>运维工具</h2><div className="actions">{links.map(([label,href])=>
      <a href={href} key={href} target={href.startsWith('#') ? '_self' : '_blank'} rel="noreferrer">{label}<ArrowUpRight/></a>)}</div>
  </section>
}

export function Runtime({health}: {health: ReturnType<typeof useQuery<Health>>}) {
  const {user} = useConsole()
  const metrics = useQuery<Metrics>('/api/metrics')
  const h = health.data, m = metrics.data, cache = m?.cache, pool = m?.db.postgres_pool
  const rate = m?.rate_limit, analytics = m?.analytics_v2
  return <div className="stack op">
    {m ? <div className="stats">
      <Stat icon={Clock3} label="本次运行时长" value={duration(m.uptime_seconds)} foot={time(m.started_at)+' 启动'}/>
      <Stat icon={Activity} color={2} label="累计请求" value={num(m.requests.total)} foot={'客户端错误 '+num(m.errors.client)+' 次'}/>
      <Stat icon={Timer} color={1} label="平均响应时间" value={m.latency_ms.count ? num(m.latency_ms.avg_ms)+' ms' : '—'} foot={num(m.latency_ms.count)+' 次采样'}/>
      <Stat icon={CircleAlert} color={3} label="服务端错误" value={num(m.errors.server)} foot={'5xx 占比 '+percent(m.errors.server,m.requests.total)}/>
    </div> : <State {...metrics} retry={metrics.reload}/>}
    <div className="op-grid">
      {h ? <Info title="站点状态" tag={<Badge tone={h.status==='ok'?'green':'red'}>{h.status==='ok'?'健康':h.status}</Badge>} items={[
        ['环境',h.environment || user.environment],['活动槽位',h.active_slot],['站点版本',revision(h.site_revision)],
        ['题库版本',revision(h.catalogue_revision)],['证明基线',revision(h.proof_base_revision)],
        ['CI 调度',h.control_plane?.ci_dispatch_mode || h.ci_dispatch_mode],['运行模式',h.mode],
        ['业务写入',h.writes_enabled==null ? '—' : h.writes_enabled ? '已启用':'已关闭'],
      ]}/> : <section className="panel"><div className="panel-head"><h2>站点状态</h2></div><State {...health} retry={health.reload}/></section>}
      {m && <Info title="数据与缓存" tag={<Database size={18}/>} items={[
        ['核心数据库',h?.core_database],['SQLite 异常',num(m.db.sqlite_errors)],
        ['PostgreSQL 连接池',pool ? num(pool.busy)+' 忙碌 / '+num(pool.limit)+' 上限' : '未报告'],
        ['连接池等待',pool ? num(pool.wait_ms)+' ms · 超时 '+num(pool.timeouts)+' 次' : '—'],
        ['快照命中率',cache ? percent(cache.snapshot_hits,cache.snapshot_hits+cache.snapshot_misses) : '—'],
        ['快照构建',cache ? num(cache.snapshot_builds)+' 次' : '—'],
        ['限流模式',rate?.mode],['限流次数',rate ? num(rate.limited_total) : '—'],['认证失败',rate ? num(rate.auth_failures) : '—'],
        ['访问统计',analytics ? analytics.enabled ? '待写入 '+num(analytics.queued_now)+' · 已写入 '+num(analytics.committed) : '已关闭' : '—'],
      ]}/>}
      {m && <><Bars title="HTTP 响应状态" data={m.requests.by_class} total={m.requests.total}/>
        <Bars title="响应时间分布" data={m.latency_ms.buckets} total={m.latency_ms.count}/></>}
    </div>
    {m && <RouteTimes metrics={m}/>}
    {m?.gateway && <GatewayStats key={m.started_at} gateway={m.gateway}/>}
    {cache && <SnapshotTimes cache={cache}/>}
    {m && <section className="panel padded"><Details title="完整进程指标" value={m}/></section>}
    <Tools/>
  </div>
}

type Worker = {
  worker_id:string; online:boolean; slots_total:number; slots_busy:number; cpu_count:number
  mem_free_mb:number; capabilities:string[]; base_revision:string; last_seen_at:number
}
type JobAge = {under_1h:number; from_1h_to_24h:number; at_least_24h:number; oldest_created_at:number}
type Dispatch = {
  ci_dispatch_mode:string; ci_v4_configured:boolean; ci_v4_inflight:number; ci_v3_inflight:number
  jobs: Counts; ci_queue:Counts; public_only:boolean; workers:Worker[]
  job_ages?:Record<string,JobAge>; generated_at?:number; pending_statement_batches?:number
}
function JobAges({data}: {data:Dispatch}) {
  const {job_ages:ages, generated_at:now, pending_statement_batches:pending} = data
  if (!ages || !now) return null
  const phases = ['v4_ready','v4_retry','v4_dispatched','v4_running','v3_queued','v3_running'].filter(k=>ages[k])
  if (!phases.length) return null
  const oldest = (created:number) => {
    const seconds = Math.max(0,now-created)
    return seconds < 60 ? '不足 1 分钟' : duration(seconds)
  }
  return <section className="panel">
    <div className="panel-head"><h2>未完成作业时长</h2>
      <small className="muted">从作业创建时算起，包含运行时间</small>
    </div>
    <div className="table-wrap"><table aria-label="未完成作业时长">
      <thead><tr><th>阶段</th><th>作业数</th><th>不足 1 小时</th><th>1 至不足 24 小时</th><th>至少 24 小时</th><th>最长时长</th></tr></thead>
      <tbody>{phases.map(phase=>{
        const row = ages[phase]
        return <tr key={phase}>
          <td>{phase.startsWith('v4_') && 'v4 '}{labels[phase]}</td>
          <td><b>{num(data.ci_queue[phase])}</b></td>
          <td>{num(row.under_1h)}</td><td>{num(row.from_1h_to_24h)}</td>
          <td>{row.at_least_24h ? <Badge tone="amber">{num(row.at_least_24h)}</Badge> : '0'}</td>
          <td title={time(row.oldest_created_at)}>{oldest(row.oldest_created_at)}</td>
        </tr>
      })}</tbody>
    </table></div>
    {!!pending && <p className="padded muted">运行中的语句检查有 {num(pending)} 批仍在等待全部子任务确认派发。</p>}
  </section>
}
export function Workers() {
  const query = useQuery<Dispatch>('/api/v1/console/dispatch?view=active')
  const d = query.data, queue = d?.ci_queue
  const all = d?.workers || []
  const active = all.filter(w=>w.online)
  const slots = active.reduce((n,w)=>n+w.slots_total,0)
  const busy = active.reduce((n,w)=>n+w.slots_busy,0)
  const [search,setSearch] = useState('')
  const [status,setStatus] = useState('')
  const rows = all.filter(w=>(!status || w.online===(status==='online')) &&
    [w.worker_id,...w.capabilities].some(value=>String(value).toLowerCase().includes(search.trim().toLowerCase())))
  if (!d || !queue) return <State {...query} retry={query.reload}/>
  return <div className="stack op">
    <div className="stats">
      <Stat icon={Server} label="在线节点" value={num(active.length)+' / '+num(all.length)} foot="最近 180 秒有心跳"/>
      <Stat icon={Cpu} color={2} label="在线节点槽位" value={num(slots)} foot={num(busy)+' 忙碌 · '+num(slots-busy)+' 空闲'}/>
      <Stat icon={Gauge} color={1} label="槽位利用率" value={percent(busy,slots)} foot="仅统计在线节点"/>
      <Stat icon={Network} color={3} label="心跳超时" value={num(all.length-active.length)} foot="超过 180 秒无心跳"/>
    </div>
    <div className="op-grid">
      <Info title={d.public_only ? '公开作业调度' : '全部作业调度'} tag={<a href="#submissions">查看提交</a>} items={[
        ['调度模式',d.ci_dispatch_mode],['CI v4',d.ci_v4_configured ? '已配置' : '未配置'],
        ['排队中',num(d.jobs.queued || 0)],['正在运行',num(d.jobs.running || 0)],
        ['v3 排队',num(queue.v3_queued)],['v3 运行',num(queue.v3_running)],
      ]}/>
      <Bars title="CI v4 作业阶段" unit="个作业" total={d.ci_v4_inflight} data={{
        v4_ready:queue.v4_ready, v4_retry:queue.v4_retry,
        v4_dispatched:queue.v4_dispatched, v4_running:queue.v4_running,
      }}/>
    </div>
    <small className="muted">排队数包含等待重试和已派发的作业。已派发表示 CI 收到作业后，控制平面仍在等待运行状态回传。</small>
    <JobAges data={d}/>
    <section className="panel">
      <div className="panel-head"><h2>已注册节点</h2><div className="toolbar">
        <input aria-label="搜索节点" placeholder="搜索节点或能力" type="search" value={search} onChange={e=>setSearch(e.target.value)}/>
        <select aria-label="节点状态" value={status} onChange={e=>setStatus(e.target.value)}>
          <option value="">全部状态</option><option value="online">在线</option><option value="stale">心跳超时</option>
        </select>
      </div></div>
      {rows.length>0 ? <div className="table-wrap"><table><thead><tr>
        <th>节点</th><th>状态</th><th>忙碌 / 总槽位</th><th>CPU 核数</th><th>可用内存</th><th>基线版本</th><th>最后心跳</th>
      </tr></thead><tbody>{rows.map(w=><tr key={w.worker_id}>
        <td><b>{w.worker_id}</b><small className="subline">{w.capabilities.join(' · ')}</small></td>
        <td>{w.online ? <Badge tone="green">在线</Badge> : <Badge tone="amber">心跳超时</Badge>}</td>
        <td>{num(w.slots_busy)} / {num(w.slots_total)}</td><td>{w.cpu_count || '—'}</td><td>{num(w.mem_free_mb)} MB</td>
        <td>{revision(w.base_revision)}</td><td>{time(w.last_seen_at)}</td>
      </tr>)}</tbody></table></div> : <State {...query} empty retry={query.reload}/>}
    </section>
    <small className="muted">节点列表显示控制平面登记的最近一次心跳。CI v4 集群的完整状态见 <a href="https://monitor.goldbach.tech/" target="_blank" rel="noreferrer">CI 监控</a>。</small>
  </div>
}
type Entry = {handle:string; points:number; accepted_count:number}
export function Rankings() {
  const {go} = useConsole()
  const query = useQuery<{rankings: Entry[]}>('/api/v1/rankings?limit=200')
  const [search, setSearch] = useState('')
  const [offset,setOffset] = useState(0)
  const leaders = query.data?.rankings || []
  const rows = leaders.map((row,i)=>({...row, rank:i+1})).filter(row=>row.handle.toLowerCase().includes(search.trim().toLowerCase()))
  const limit = 25
  return <section className="panel op">
    <div className="panel-head"><div><h2>贡献积分 · 前 200 名</h2>
      <small className="muted">积分含证明提交与难题标记奖励，按积分、通过数排序。</small></div>
      <input aria-label="搜索贡献者" type="search" placeholder="搜索贡献者" value={search}
        onChange={e=>{setSearch(e.target.value); setOffset(0)}}/>
    </div>
    {rows.length>0 ? <div className="table-wrap"><table>
      <thead><tr><th>排名</th><th>贡献者</th><th>积分</th><th>已通过提交</th><th>记录</th></tr></thead>
      <tbody>{rows.slice(offset,offset+limit).map(r=><tr key={r.handle}>
        <td>{r.rank<=3 ? <Badge tone={r.rank===1?'amber':r.rank===2?'purple':'blue'}>#{r.rank}</Badge> : r.rank}</td>
        <td><b>{r.handle}</b></td><td><div className="actions"><progress max={Math.max(1,leaders[0].points)} value={r.points}/>{num(r.points)}</div></td>
        <td>{num(r.accepted_count)}</td>
        <td><button className="ghost" onClick={()=>go('submissions?handle='+encodeURIComponent(r.handle))}>查看提交<ArrowUpRight/></button></td>
      </tr>)}</tbody>
    </table></div> : <State {...query} empty retry={query.reload}/>}
    {(rows.length>limit || offset>0) && <Pager total={rows.length} limit={limit} offset={offset} setOffset={setOffset}/>}
  </section>
}

const bytes = (value:number)=>value>=1048576 ? num(value/1048576)+' MiB' : num(value/1024)+' KiB'
export function Policy() {
  const query = useQuery('/api/v1/policy')
  const p = query.data
  if (!p) return <State {...query} retry={query.reload}/>
  return <div className="stack op">
    <div className="stats">
      <Stat icon={Layers} label="策略版本" value={p.policy_version} foot={p.lean_toolchain}/>
      <Stat icon={Boxes} color={1} label="源码包上限" value={bytes(p.max_bundle_bytes)} foot={'当前令牌 · '+p.bundle_profile}/>
      <Stat icon={Database} color={2} label="单文件上限" value={bytes(p.max_file_bytes)} foot="受源码包总量约束"/>
      <Stat icon={Network} color={3} label="归约深度上限" value={num(p.max_cut_depth)} foot={'每次 '+p.min_cut_premises+'–'+p.max_cut_premises+' 个前提'}/>
    </div>
    <div className="op-grid">
      <Info title="提交与编译" items={[
        ['文件数上界',num(p.max_bundle_files)],['解压上限',bytes(p.max_bundle_decompressed_bytes)],
        ['辅助目录深度',num(p.max_subdir_depth)],['外部依赖上限',num(p.max_outside_closure)],
        ['命题长度',num(p.max_statement_chars)+' 字符'],['已验证导入摘要',revision(p.verified_imports_sha256)],
      ]}/>
      <Info title="发布与审核" items={[
        ['动态研究桌上限',p.max_dynamic_desks],['每桌材料数上限',p.max_desk_materials],
        ['发布者基础分上限',num(p.publish_max_task_points_base)],['管理员基础分上限',num(p.max_task_points_base)],
        ['每人待审标记上限',p.hard_flag_max_pending_per_user],['难题奖励',num(p.hard_flag_reward_points)+' 分'],
      ]}/>
    </div>
    <section className="panel padded stack">
      {[['编译配置',p.compile_profiles],['支持的工具',p.harnesses],['允许的导入前缀',p.always_allowed_import_prefixes]].map(([title,values])=>
        <div className="op-tags" key={title}><h2>{title}</h2>
          <div className="actions">{values.map((s:string)=><Badge key={s}>{s}</Badge>)}</div>
        </div>)}
      <Details title="受限表达式" value={p.forbidden_patterns.join('\n')}/>
      <Details title="完整验证策略" value={p}/>
    </section>
  </div>
}

const actionNames: Record<string,string> = {
  'token.issue':'签发令牌','token.update_scopes':'更改令牌权限','token.revoke':'撤销令牌',
  'desk.create':'创建研究桌','desk.update':'编辑研究桌','desk.visibility':'更改研究桌可见性','desk.delete':'移除研究桌',
  'route.create':'创建路线','route.upsert':'保存路线','route.approve':'批准路线','route.reject':'驳回路线','route.delete':'移除路线',
  'task.create':'创建任务','task.move':'移动任务','task.update':'编辑任务','task.visibility':'更改任务可见性',
  'task.close':'关闭任务','task.reopen':'重开任务','task.delete':'移除任务',
  'hard_flag.created':'标记难题','hard_flag.approved':'通过难题标记','hard_flag.rejected':'驳回难题标记',
  'hard_flag.permission_restored':'恢复标记权限','hard_flag.superseded':'标记失效',
  'agent_exchange.toggle':'切换 AI 交流开关','agent_exchange.create':'发布 AI 交流',
  'agent_exchange.edit':'编辑 AI 交流','agent_exchange.delete':'删除 AI 交流',
  'agent_exchange.restore':'恢复 AI 交流','agent_exchange.user_mute':'禁言 AI 交流用户',
  'agent_exchange.user_unmute':'解除 AI 交流禁言',
  'task_rating.delete':'删除题目评价','task_rating_labels.update':'更新题目评价标签阈值',
}
type AuditEvent = {seq:number; action:string; actor_handle:string; target:string; created_at:number}
type Log = {events:AuditEvent[]; total:number; actions:string[]; offset:number; limit:number}
export function Audit() {
  const {isAdmin} = useConsole()
  const [text,setText] = useState('')
  const [search,setSearch] = useState('')
  const [action,setAction] = useState('')
  const [offset,setOffset] = useState(0)
  const params = new URLSearchParams({action, q:search, offset:String(offset), limit:'25'})
  const query = useQuery<Log>(isAdmin ? '/api/v1/console/audit?'+params : null)
  const data = query.data
  if (!isAdmin) return null
  return <section className="panel op">
    <div className="panel-head"><h2>操作记录</h2>
      <form className="toolbar" onSubmit={e=>{e.preventDefault(); setOffset(0); setSearch(text.trim())}}>
        <select value={action} aria-label="操作类型" onChange={e=>{setAction(e.target.value);setOffset(0)}}>
          <option value="">全部操作</option>
          {(data?.actions || (action ? [action] : [])).map(a=><option value={a} key={a}>{actionNames[a] || a}</option>)}
        </select>
        <input type="search" aria-label="搜索操作记录" maxLength={256} value={text} placeholder="操作人、对象或操作代码" onChange={e=>setText(e.target.value)}/>
        <button className="primary"><Search/>查询</button>
        {(search || action || text) && <button type="button" onClick={()=>{setAction('');setSearch('');setText('');setOffset(0)}}>重置</button>}
      </form>
    </div>
    {data && data.events.length>0 ? <div className="table-wrap"><table>
      <thead><tr><th>序号</th><th>操作</th><th>操作人</th><th>对象</th><th>北京时间</th></tr></thead>
      <tbody>{data.events.map(row=><tr key={row.seq}>
        <td className="muted">#{row.seq}</td>
        <td>{actionNames[row.action] || row.action}
          {actionNames[row.action] && <small className="mono subline">{row.action}</small>}</td>
        <td>{row.actor_handle || '—'}</td><td className="mono op-target">{row.target || '—'}</td>
        <td>{time(row.created_at)}</td>
      </tr>)}</tbody>
    </table></div> : <State {...query} empty retry={query.reload}/>}
    {data && <Pager {...data} setOffset={setOffset}/>}
  </section>
}
