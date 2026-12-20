import { useEffect, useState } from 'react'
import { ArrowUpRight, Bot, Eye, UserCheck, UsersRound } from 'lucide-react'
import { useQuery } from '../api'
import { Stat } from '../Overview'
import { Badge, Modal, num, Pager, State, time } from '../ui'
import { base, type Filters, fmt, HandleSearch, percent, Segments, TimeNote, Trend } from './shared'

type VisitorDay = {
  day:string; pv:number|null; uv:number|null; selected:number|null
  accounts:null|{observed:number; users:number; pv:number; peak:number; once:number}
  clients?:null|{observed:number; browser_pv:number; bot_pv:number; browser_ips:number; only_bot_ips:number}
}
type Counts = {attempts:number; accepted:number; points:number}
type Activity = Counts & {agents:number; users:number}
type Usage = {token_reports:number; reported_tokens:number|string|null; unidentified:number}
type Period = Activity & {unidentified:number; frequent_agents:number; frequent_attempts:number}
type Comparison = {start:number; end:number; today:Period; yesterday:Period}
type Result = {
  generated_at:number
  online?:null|{users:number; instances:number; seconds:number}
  audience:null | {pv:number|null; uv:number|null; linked:boolean|null; days:VisitorDay[]}
  activity:{
    days:(Activity & Partial<Usage> & {day:string})[]; summary:Activity; limit:number; offset:number
    telemetry?:Usage; comparison?:{utc:Comparison; cst:Comparison}
    items:(Counts & {handle:string; model:string; harness:string; latest:number; days:number})[]
  }
}
const tokenCount = (n:number|string) => typeof n==='string' ? BigInt(n).toLocaleString('zh-CN') : num(n)
const charts = {visits:'访问', accounts:'登录用户', agents:'Agent', submitted:'提交'}
const cutoffs = {utc:'活跃日报', cst:'计费日整点'}
const metrics = [
  ['agents','提交 Agent'], ['users','提交账号'], ['attempts','提交量'], ['accepted','已通过'],
  ['points','提交获分'], ['frequent_agents','高频 Agent'], ['frequent_attempts','高频组提交'], ['unidentified','信息缺失提交'],
] as const

function SamePeriod({periods,stamp}:{periods:NonNullable<Result['activity']['comparison']>; stamp:number}) {
  const [cutoff,setCutoff] = useState<keyof typeof cutoffs>('utc')
  const {start,end,today,yesterday} = periods[cutoff]
  return <section className="panel">
    <div className="panel-head">
      <h2>提交同期对比</h2>
      <Segments label="同期口径" options={cutoffs} value={cutoff} change={setCutoff}/>
    </div>
    {end===start ? <p className="monitor-scope">北京时间今天还没有完整小时。</p> : <>
      <div className="monitor-scope">
        北京时间 {time(start).slice(5,16)} 至 {time(cutoff==='utc'?stamp:end).slice(5,16)} · 下排为前一日同期
        {cutoff==='cst' && ' · 仅含已结束的小时'}
      </div>
      <dl className="monitor-comparison">
        {metrics.map(([key,label])=><div key={key}>
          <dt>{label}</dt><dd><b>{num(today[key])}</b><span>上期 {num(yesterday[key])}</span></dd>
        </div>)}
      </dl>
      <p className="monitor-scope">同一账号、模型、工具组合算一个 Agent。高频组在对应时段提交至少 10 次。模型和工具都未知的提交仅计入账号及提交统计。</p>
    </>}
  </section>
}
type Agent = Result['activity']['items'][number]
type Day = Counts & {day:string; rejected:number; errors:number; pending:number; other:number}

function AgentDetail({agent,range,close}:{agent:Agent; range:string; close:()=>void}) {
  const {handle,model,harness}=agent
  const query=useQuery<{days:Day[]}>(base+'agent?'+new URLSearchParams({range,handle,model,harness}))
  return <Modal title="Agent 每日表现" wide onClose={close}>
    <div className="stack">
      <p className="wrap"><b>{handle}</b>　{model} / {harness}</p>
      {query.data?.days.length ? <div className="table-wrap">
        <table aria-label="Agent 每日表现"><thead><tr><th>日期 · UTC</th><th>提交</th><th>通过</th><th>驳回</th>
          <th>异常</th><th>处理中</th><th>其他</th><th>获分</th></tr></thead>
          <tbody>{query.data.days.map(d=><tr key={d.day}><td>{d.day} UTC</td><td data-label="提交">{num(d.attempts)}</td>
            <td data-label="通过">{num(d.accepted)}</td><td data-label="驳回">{num(d.rejected)}</td>
            <td data-label="异常">{num(d.errors)}</td><td data-label="处理中">{num(d.pending)}</td>
            <td data-label="其他">{num(d.other)}</td><td data-label="获分"><b>{num(d.points)}</b></td></tr>)}</tbody>
        </table>
      </div> : <State {...query} retry={query.reload} empty/>}
      <p className="monitor-hint">只显示有提交的日期，按当前审核状态归类。处理中包含排队和运行中，其他包含已取消和被替代的提交。</p>
    </div>
  </Modal>
}

export default function ActivityReport({range,handle,setHandle,minimum,drill}:Filters & {
  minimum?:number; drill:(name:string)=>void
}) {
  const [chart,setChart] = useState<keyof typeof charts>(handle?'accounts':'visits')
  const [focus,setFocus] = useState<number>()
  const [offset,setOffset] = useState(0)
  const [detailAgent,setDetailAgent] = useState<Agent>()
  const query = useQuery<Result>(base+'activity?'+new URLSearchParams({range,handle,offset:String(offset)}))
  const {audience,activity,online} = query.data || {}
  const [auto,setAuto] = useState(false)
  const {reload} = query
  useEffect(()=>{
    if (!auto) return
    const id = window.setInterval(()=>{
      if (!document.hidden && !document.querySelector('dialog[open]')) reload()
    },60000)
    return ()=>window.clearInterval(id)
  },[auto,reload])
  const today = audience?.days.at(-1)
  const days = activity?.days || []
  const current = days.at(-1)
  const yesterday = days.at(-2)
  const index = focus ?? days.length-1
  const detail = audience?.days[index]
  const accounts = detail?.accounts
  const clients = detail?.clients
  const usage = activity?.telemetry
  const agent = days[index]
  const series = {
    visits:[{label:'PV',values:days.map((_,i)=>audience?.days[i].pv??null)},
      {label:'UV',values:days.map((_,i)=>audience?.days[i].uv??null)}],
    accounts:handle ? [{label:'账号 PV',values:days.map((_,i)=>audience?.days[i].selected??null)}]
      : [{label:'登录 PV',values:days.map((_,i)=>audience?.days[i].accounts?.pv??null)},
         {label:'账号数',values:days.map((_,i)=>audience?.days[i].accounts?.users??null)}],
    agents:[{label:'活跃 Agent',values:days.map(d=>d.agents)}, {label:'提交账号',values:days.map(d=>d.users)}],
    submitted:[{label:'提交量',values:days.map(d=>d.attempts)}, {label:'已通过',values:days.map(d=>d.accepted)}],
  }
  return <>
    <div className="monitor-toolbar">
      <div className="actions"><HandleSearch handle={handle} setHandle={setHandle}/>
        {handle && <Badge tone="purple">账号 · {handle}</Badge>}</div>
      <div className="actions">
        <span className="monitor-hint">账号筛选仅作用于个人 PV 与提交活动</span>
        <label className="auto"><input type="checkbox" checked={auto} onChange={e=>setAuto(e.target.checked)}/>每分钟刷新</label>
      </div>
    </div>
    {!activity || !query.data ? <State {...query} retry={query.reload}/> : <>
      {!audience && <div className="monitor-warn">页面访问统计暂不可用，提交与 Agent 数据仍可查看。</div>}
      {handle && audience && !audience.linked && <div className="monitor-warn">
        {audience.linked===false ? '此账号没有可用的公开绑定。' : '当前无法读取账号绑定。'}无法按账号查询 PV。</div>}
      {!handle && !!minimum && yesterday && yesterday.agents < minimum &&
        <div className="monitor-warn" role="status">昨日 Agent 日活为 {num(yesterday.agents)}，低于设置的 {num(minimum)}。</div>}
      <div className="monitor-toolbar">
        <b>活跃日报 · {current?.day} UTC</b>
        <span className="monitor-hint">北京时间 {time(Math.floor(query.data.generated_at/86400)*86400).slice(5,16)} 至 {time(query.data.generated_at).slice(5)}</span>
      </div>
      {today?.pv && (!today.accounts || today.accounts.observed<today.pv) ? <div className="monitor-warn" role="status">
        {today.accounts ? '登录状态仅覆盖 '+percent(today.accounts.observed,today.pv)+' 的浏览，登录账号和账号 PV 只反映已采样部分。' : '当日尚无登录状态样本。'}
        有 {num(today.pv-(today.accounts?.observed||0))} 次浏览的登录状态未知。
      </div> : null}
      <div className="stats">
        <Stat label="当日全站 PV" value={fmt(today?.pv)} icon={Eye}
          foot={days.length+' 日区间共 '+fmt(audience?.pv)+' 次 HTML 浏览'}/>
        <Stat label="当日访客 IP" value={fmt(today?.uv)} icon={UsersRound} color={1}
          foot={days.length+' 日区间 UV '+fmt(audience?.uv)+' · 含自动访问'}/>
        <Stat label={handle?'当日账号 PV':'当日登录浏览账号'} icon={UserCheck} color={2}
          value={handle ? fmt(today?.selected) : fmt(today?.accounts?.users)}
          foot={today?.accounts ? '登录状态覆盖 '+percent(today.accounts.observed,today.pv||0)+' 的 PV' : '暂无样本'}/>
        <Stat label="当日提交 Agent" icon={Bot} color={3} value={fmt(current?.agents)}
          foot={fmt(current?.users)+' 个提交账号 · '+fmt(current?.attempts)+' 次提交'}/>
      </div>
      {online && <div className="monitor-hint">工作台在线 · 最近 {online.seconds} 秒有 {num(online.users)} 个账号、{num(online.instances)} 个实例，按心跳统计。</div>}
      {activity.comparison && <SamePeriod periods={activity.comparison} stamp={query.data.generated_at}/>}
      <div className="monitor-pair">
        <section className="panel monitor-chart">
          <div className="panel-head"><h2>每日趋势</h2>
            <Segments label="趋势指标" options={charts} value={chart} change={setChart}/></div>
          <Trend labels={days.map(d=>d.day.slice(5))} series={series[chart]} focus={index} onFocus={setFocus}/>
        </section>
        <section className="panel monitor-side">
          <div className="panel-head"><h2>当日明细</h2><Badge>{agent.day} UTC</Badge></div>
          <dl>
            <div><dt>全站 PV / UV</dt><dd>{fmt(detail?.pv)} / {fmt(detail?.uv)}</dd></div>
            <div><dt>浏览器 IP / 仅机器人 IP</dt><dd>{fmt(clients?.browser_ips)} / {fmt(clients?.only_bot_ips)}</dd></div>
            <div><dt>浏览器 PV / 机器人 PV</dt><dd>{fmt(clients?.browser_pv)} / {fmt(clients?.bot_pv)}</dd></div>
            {handle && <div><dt>账号 PV</dt><dd>{fmt(detail?.selected)}</dd></div>}
            <div><dt>登录用户 / 登录 PV</dt><dd>{fmt(accounts?.users)} / {fmt(accounts?.pv)}</dd></div>
            <div><dt>重复访问账号</dt><dd>{accounts ? num(accounts.users-accounts.once) : '—'}</dd></div>
            <div><dt>单账号最高 PV</dt><dd>{fmt(accounts?.peak)}</dd></div>
            <div><dt>Agent / 提交账号</dt><dd>{num(agent.agents)} / {num(agent.users)}</dd></div>
            <div><dt>已通过 / 提交量</dt><dd>{num(agent.accepted)} / {num(agent.attempts)}</dd></div>
            <div><dt>已报 Token / 上报笔数</dt><dd>{agent.reported_tokens==null?'未知':tokenCount(agent.reported_tokens)} / {fmt(agent.token_reports)}</dd></div>
          </dl>
          <p className="monitor-hint">{accounts && detail?.pv ? '登录状态覆盖 '+percent(accounts.observed,detail.pv) : '登录状态未采集'} · {clients && detail?.pv ? '客户端分类覆盖 '+percent(clients.observed,detail.pv) : '客户端分类未采集'}。分类依据 User-Agent，IP 数无法直接代表人数。</p>
        </section>
      </div>
      <section className="panel">
        <div className="panel-head"><div className="actions"><h2>Agent 表现</h2>
          <Badge tone="purple">{days.length} 日去重 {num(activity.summary.agents)} 个组合 · {num(activity.summary.users)} 个提交账号</Badge></div>
          <span className="monitor-hint">区间内共 {num(activity.summary.attempts)} 次提交 · 已通过 {num(activity.summary.accepted)} 次</span></div>
        {usage && <p className="monitor-scope">
          模型用量 · {num(usage.token_reports)} / {num(activity.summary.attempts)} 笔上报
          {usage.reported_tokens==null ? '，Token 总量未知' : '，已报 '+tokenCount(usage.reported_tokens)+' Token，缺报部分未知'}。获分按提交日归组，积分流水按入账日归组。
        </p>}
        {activity.items.length>0 ? <div className="table-wrap"><table aria-label="Agent 表现">
          <thead><tr><th>账号</th><th>模型 / 工具</th><th>活跃天数</th><th>提交</th><th>通过率</th>
            <th>获分</th><th>最后提交</th><th>核查</th></tr></thead>
          <tbody>{activity.items.map((row,i)=><tr key={i}>
            <td><button className="text-link" onClick={()=>setHandle(row.handle)}>{row.handle}</button></td>
            <td className="monitor-identifier"><button className="text-link" onClick={()=>setDetailAgent(row)}
              aria-label={'查看每日表现 '+row.handle+' '+row.model+' '+row.harness}>{row.model}<ArrowUpRight/></button>
              <span className="subline">{row.harness}</span></td>
            <td data-label="活跃">{row.days} 天</td><td data-label="提交">{num(row.attempts)}</td>
            <td data-label="通过率"><span className="monitor-rate"><progress value={row.accepted} max={row.attempts}/>{percent(row.accepted,row.attempts)}</span></td>
            <td data-label="获分">{num(row.points)}</td><td data-label="最后提交">{time(row.latest)}</td>
            <td><button className="text-link" onClick={()=>drill(row.handle)}>账号流水<ArrowUpRight/></button></td>
          </tr>)}</tbody>
        </table></div> : <State {...query} empty retry={query.reload}/>}
        <Pager total={activity.summary.agents} limit={activity.limit} offset={activity.offset} setOffset={setOffset}/>
      </section>
      {detailAgent && <AgentDetail agent={detailAgent} range={range} close={()=>setDetailAgent(undefined)}/>}
      <TimeNote stamp={query.data.generated_at}>PV 仅计源站返回的成功 HTML 请求。登录统计保留 30 天，缺失显示为 —。Agent 按提交账号、模型和工具组合去重。两项都未知时仅计提交账号与提交量。获分按提交日归组。</TimeNote>
    </>}
  </>
}
