import { useState } from 'react'
import { ArrowDownLeft, ArrowUpRight, CircleAlert, Scale } from 'lucide-react'
import { useQuery } from '../api'
import { Stat } from '../Overview'
import { SubmissionDetail } from '../Submissions'
import { Badge, num, Pager, State, time } from '../ui'
import { base, type Filters, HandleSearch, signed, TimeNote, Trend } from './shared'

const ledgers = {platform:'平台计分', desk:'研究桌贡献', impact:'影响分', heartbeat:'心跳积分'}
type Ledger = keyof typeof ledgers
const notes:Record<Ledger,string> = {
  platform:'提交按通过完成时间入账，难题奖励按批准时间入账。跨日审核会与活跃日报的提交日获分产生差额。',
  desk:'按单桌核算首解、独立解、奖池分摊、切分和调账。调账含同步的难题奖励。',
  impact:'按入账日统计已结算的引用奖励。历史待确认作者不计入已发放积分。',
  heartbeat:'仅统计展示任务产生的小时心跳奖励。',
}
const sources:Record<string,string> = {
  submission:'提交通过', flag:'难题奖励', first:'首解', independent:'独立解', cut:'切分',
  adjustment:'积分调整', share:'奖池分摊', impact:'引用奖励', heartbeat:'小时心跳',
}
type Report = {
  generated_at:number; threshold:number; issued:number; deducted:number; net:number
  total:number; zeros:number; large:number; limit:number; offset:number
  days:{day:string; net:number; count:number}[]
  sources:{kind:string; net:number; count:number}[]
  items:{at:number; kind:string; desk:string; handle:string; task:string|null; numerator:number; denominator:number; submission_id:string|null}[]
}
type Selection = Filters & {ledger:Ledger; desk:string; mode:string}

export default function PointReport(filters:Filters) {
  const [ledger,setLedger] = useState<Ledger>('platform')
  const [desk,setDesk] = useState('')
  const [mode,setMode] = useState('all')
  const desks = useQuery<{desks:string[]}>('/api/v1/console/services')
  const selection = {...filters, ledger, desk, mode}
  return <>
    <div className="monitor-toolbar">
      <div className="actions">
        <select aria-label="积分账本" value={ledger} onChange={e=>{
          const next=e.target.value as Ledger
          setLedger(next);setMode('all')
          if(next==='desk' && !desk)setDesk('goldbach')
        }}>
          {Object.entries(ledgers).map(([key,title])=><option key={key} value={key}>{title}</option>)}
        </select>
        <select aria-label="积分研究桌" value={desk} onChange={e=>setDesk(e.target.value)}>
          {ledger!=='desk' && <option value="">全部研究桌</option>}
          {(desks.data?.desks || ['goldbach']).map(name=><option key={name} value={name}>{name}</option>)}
        </select>
        <select aria-label="积分筛选" value={mode} onChange={e=>setMode(e.target.value)}>
          <option value="all">全部流水</option><option value="large">大额变动</option>
          <option value="negative">负向调整</option><option value="zero">零分记录</option>
        </select>
      </div>
      <HandleSearch key={filters.handle} {...filters}/>
    </div>
    {desks.error && <div className="monitor-warn">研究桌列表不可用。<button onClick={desks.reload}>重试</button></div>}
    <PointRows {...selection} key={JSON.stringify([ledger,desk,mode,filters.range,filters.handle])}/>
  </>
}

function PointRows({range, handle, setHandle, ledger, desk, mode}:Selection) {
  const [offset,setOffset] = useState(0)
  const [focus,setFocus] = useState<number>()
  const [submission,setSubmission] = useState<string|null>(null)
  const query = useQuery<Report>(base+'points?'+new URLSearchParams({ledger,desk,mode,range,handle,offset:String(offset)}))
  const data = query.data
  if(!data) return <State {...query} retry={query.reload}/>
  return <>
    <div className="monitor-hint">{data.days[0]?.day} 至 {data.days.at(-1)?.day} UTC · 积分按入账日统计，表内时间为北京时间。积分与模型用量、流量费用分别核算。</div>
    <div className="stats">
      <Stat label="累计发放" icon={ArrowUpRight} value={signed(data.issued)} foot={ledgers[ledger]+' · 区间正向积分'} color={1}/>
      <Stat label="累计扣减" icon={ArrowDownLeft} value={signed(data.deducted)} foot={'零分记录 '+num(data.zeros)+' 笔'} color={3}/>
      <Stat label="净变动" icon={Scale} value={signed(data.net)} foot={'共 '+num(data.total)+' 笔流水'}/>
      <Stat label="大额变动" icon={CircleAlert} value={num(data.large)} foot={'单笔绝对值 ≥ '+num(data.threshold)+' 分'} color={2}/>
    </div>
    <div className="monitor-pair">
      <section className="panel monitor-chart">
        <div className="panel-head"><h2>每日积分净变动</h2>
          <div className="actions"><Badge tone="purple">{ledgers[ledger]}</Badge>{handle && <Badge>{handle}</Badge>}</div></div>
        <Trend labels={data.days.map(d=>d.day.slice(5))} focus={focus??data.days.length-1} onFocus={setFocus}
          series={[{label:'净变动',values:data.days.map(d=>d.net)}]}/>
      </section>
      <section className="panel monitor-side">
        <div className="panel-head"><h2>来源分布</h2><Badge>按笔数</Badge></div>
        <div className="monitor-sources">{data.sources.map(s=><div key={s.kind}>
          <div><span>{sources[s.kind]}</span><span>{num(s.count)} 笔 · <b>{signed(s.net)} 分</b></span></div>
          <progress value={s.count} max={data.total}/>
        </div>)}</div>
        <p className="monitor-hint">{notes[ledger]}</p>
      </section>
    </div>
    <section className="panel">
      <div className="panel-head"><div className="actions"><h2>入账明细</h2><Badge>只读</Badge></div>
        <div className="actions"><a href="#scoring-tiers">分段计分 <ArrowUpRight/></a><a href="#records">运营核查 <ArrowUpRight/></a></div></div>
      {data.items.length>0 ? <div className="table-wrap"><table aria-label="入账明细"><thead>
        <tr><th>入账时间 · 北京</th><th>账号</th><th>来源</th><th>研究桌 / 任务</th><th>变动</th><th>标记</th></tr>
      </thead><tbody>{data.items.map((row,i)=>{
        const amount=row.numerator/row.denominator
        const large=Math.abs(amount)>=data.threshold
        return <tr key={i}><td data-label="入账时间 · 北京">{time(row.at)}</td>
          <td><button className="text-link" onClick={()=>setHandle(row.handle)}>{row.handle}</button></td>
          <td data-label="来源">{row.submission_id ?
            <button className="text-link" onClick={()=>setSubmission(row.submission_id)}>{sources[row.kind]} <ArrowUpRight/></button>
            : sources[row.kind]}</td>
          <td className="monitor-identifier">{row.desk}{row.task && <span className="subline">{row.task}</span>}</td>
          <td data-label="变动"><strong className={amount<0?'monitor-loss':amount>0?'monitor-gain':'muted'}>{signed(amount)}</strong>
            {row.denominator!==1 && <span className="subline">{row.numerator} / {row.denominator}</span>}</td>
          <td>{large && <Badge tone="amber">大额</Badge>} {amount<0 ? <Badge tone="red">扣减</Badge> :
            amount===0 ? <Badge>零分</Badge> : !large && <Badge tone="green">入账</Badge>}</td>
        </tr>
      })}</tbody></table></div> : <State {...query} retry={query.reload} empty/>}
      <Pager {...data} setOffset={setOffset}/>
    </section>
    {submission && <SubmissionDetail id={submission} close={()=>setSubmission(null)}/>}
    <TimeNote stamp={data.generated_at}>汇总随当前筛选变化。分摊积分保留原始分数，合计后显示至多三位小数。各账本可能包含相同奖励，不跨账本合计。</TimeNote>
  </>
}
