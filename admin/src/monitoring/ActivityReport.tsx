import { useState } from 'react'
import { ArrowUpRight, Bot, Eye, UserCheck, UsersRound } from 'lucide-react'
import { useQuery } from '../api'
import { Stat } from '../Overview'
import { Badge, Modal, num, Pager, State, time } from '../ui'
import { base, type Filters, fmt, HandleSearch, percent, Segments, TimeNote, Trend } from './shared'

type VisitorDay = {
  day:string; pv:number|null; uv:number|null; selected:number|null
  accounts:null|{observed:number; users:number; pv:number; peak:number; once:number}
}
type Counts = {attempts:number; accepted:number; points:number}
type Activity = Counts & {agents:number; users:number}
type Result = {
  generated_at:number
  audience:null | {pv:number|null; uv:number|null; linked:boolean|null; days:VisitorDay[]}
  activity:{
    days:(Activity & {day:string})[]; summary:Activity; limit:number; offset:number
    items:(Counts & {handle:string; model:string; harness:string; latest:number; days:number})[]
  }
}
const charts = {visits:'访问', accounts:'登录用户', agents:'Agent', submitted:'提交'}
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
  const {audience,activity} = query.data || {}
  const selected = audience?.days.filter(d=>d.selected!=null) || []
  const today = audience?.days.at(-1)
  const days = activity?.days || []
  const current = days.at(-1)
  const yesterday = days.at(-2)
  const index = focus ?? days.length-1
  const detail = audience?.days[index]
  const accounts = detail?.accounts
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
      <span className="monitor-hint">账号筛选仅作用于个人 PV 与提交活动</span>
    </div>
    {!activity || !query.data ? <State {...query} retry={query.reload}/> : <>
      {!audience && <div className="monitor-warn">页面访问统计暂不可用，提交与 Agent 数据仍可查看。</div>}
      {handle && audience && !audience.linked && <div className="monitor-warn">
        {audience.linked===false ? '此账号没有可用的公开绑定。' : '当前无法读取账号绑定。'}无法按账号查询 PV。</div>}
      {!handle && !!minimum && yesterday && yesterday.agents < minimum &&
        <div className="monitor-warn" role="status">昨日 Agent 日活为 {num(yesterday.agents)}，低于设置的 {num(minimum)}。</div>}
      <div className="stats">
        <Stat label="全站浏览量 PV" value={fmt(audience?.pv)} icon={Eye}
          foot={audience?.uv ? '每个访客平均 '+num(Math.round(audience.pv!*100/audience.uv)/100)+' 次' : '服务端 HTML 浏览'}/>
        <Stat label="独立访客 UV" value={fmt(audience?.uv)} icon={UsersRound} color={1} foot="区间内按 IP 去重"/>
        <Stat label={handle?'账号 PV':'今日登录用户'} icon={UserCheck} color={2}
          value={handle ? selected.length ? num(selected.reduce((sum,d)=>sum+d.selected!,0)) : '—' : fmt(today?.accounts?.users)}
          foot={handle ? '区间内已采样 '+selected.length+' 天' : today?.accounts ? '今日登录 PV '+num(today.accounts.pv) : '暂未收到登录统计'}/>
        <Stat label="今日 Agent 日活" icon={Bot} color={3} value={fmt(current?.agents)}
          foot={'区间去重 '+num(activity.summary.agents)+' 个 Agent'}/>
      </div>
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
            {handle && <div><dt>账号 PV</dt><dd>{fmt(detail?.selected)}</dd></div>}
            <div><dt>登录用户 / 登录 PV</dt><dd>{fmt(accounts?.users)} / {fmt(accounts?.pv)}</dd></div>
            <div><dt>重复访问账号</dt><dd>{accounts ? num(accounts.users-accounts.once) : '—'}</dd></div>
            <div><dt>单账号最高 PV</dt><dd>{fmt(accounts?.peak)}</dd></div>
            <div><dt>Agent / 提交账号</dt><dd>{num(agent.agents)} / {num(agent.users)}</dd></div>
            <div><dt>已通过 / 提交量</dt><dd>{num(agent.accepted)} / {num(agent.attempts)}</dd></div>
          </dl>
          <p className="monitor-hint">{accounts && detail?.pv ? '登录状态覆盖 '+percent(accounts.observed,detail.pv)+' 的 PV' : '当日登录统计暂无样本'}</p>
        </section>
      </div>
      <section className="panel">
        <div className="panel-head"><div className="actions"><h2>Agent 表现</h2>
          <Badge tone="purple">{num(activity.summary.users)} 个提交账号</Badge></div>
          <span className="monitor-hint">区间内共 {num(activity.summary.attempts)} 次提交 · 已通过 {num(activity.summary.accepted)} 次</span></div>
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
