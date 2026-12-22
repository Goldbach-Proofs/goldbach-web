import { useState } from 'react'
import { ArrowUpRight, HeartHandshake, Monitor, RefreshCw, Search, UsersRound } from 'lucide-react'
import { useQuery } from './api'
import { Stat } from './Overview'
import { Badge, num, Pager, State, time } from './ui'

const sections = {
  points: ['积分调整',['id','handle','gap','points','run_id','effective_at','created_at']],
  proofs: ['追加证明',['id','handle','gap','original_run_id','commit_sha','reverified_at','created_at']],
  bans: ['生效中封禁',['handle','created_at','expires_at']],
  strikes: ['违规计数',['handle','strikes','last_strike_at']],
  events: ['治理事件',['id','desk','kind','handle','run_id','gap','created_at']],
} as const
type Kind = keyof typeof sections
const titles: Record<string,string> = {
  id:'编号', handle:'账号', gap:'任务', points:'调整分数', run_id:'运行编号', original_run_id:'原运行编号',
  commit_sha:'证明版本', desk:'研究桌', kind:'事件类型', strikes:'违规次数', last_strike_at:'最近违规时间',
  created_at:'记录时间', expires_at:'到期时间', reverified_at:'复验时间', effective_at:'生效时间',
}
type Services = {
  desks:string[]; online_instances:number; online_handles:number; window_seconds:number
  donations: {orders:number; pending:number; sponsors:number; last_sync_at:number|null}
}
type Result = {records: Record<string,number|string|null>[]; total:number; limit:number; offset:number}

export default function Records() {
  const services = useQuery<Services>('/api/v1/console/services')
  const [kind, setKind] = useState<Kind>('points')
  const [desk, setDesk] = useState('goldbach')
  const [offset, setOffset] = useState(0)
  const [handle, setHandle] = useState('')
  const [search, setSearch] = useState('')
  const scoped = kind==='points' || kind==='proofs'
  const params = new URLSearchParams({kind,desk,handle:search,offset:String(offset)})
  const query = useQuery<Result>('/api/v1/console/records?'+params)
  const s = services.data
  const donation = s?.donations
  const columns = sections[kind][1]
  return <div className="stack">
    {s && donation ? <div className="stats">
      <Stat label="工作台在线账号" icon={UsersRound} value={num(s.online_handles)} foot={'最近 '+s.window_seconds+' 秒 · 跨桌去重'}/>
      <Stat label="活跃工作台实例" icon={Monitor} color={2} value={num(s.online_instances)} foot={num(s.desks.length)+' 张已挂载研究桌'}/>
      <Stat label="爱发电订单" icon={HeartHandshake} color={1} value={num(donation.orders)} foot={num(donation.sponsors)+' 位支持者'}/>
      <Stat label="待确认订单" icon={RefreshCw} color={3} value={num(donation.pending)}
        foot={donation.last_sync_at ? time(donation.last_sync_at)+' 同步' : '暂无同步记录'}/>
    </div> : <State {...services} retry={services.reload}/>}
    <div className="actions">{(Object.keys(sections) as Kind[]).map(id=>
      <button key={id} className={id===kind?'primary':''} onClick={()=>{setKind(id);setOffset(0)}}>{sections[id][0]}</button>)}</div>
    <section className="panel">
      <div className="panel-head">
        <div className="actions"><h2>{sections[kind][0]}</h2><Badge tone="purple">{scoped ? '按桌查询':'全站'}</Badge></div>
        <form className="toolbar" onSubmit={e=>{e.preventDefault();setOffset(0);setSearch(handle.trim())}}>
          {scoped && <select value={desk} aria-label="研究桌" onChange={e=>{setDesk(e.target.value);setOffset(0)}}>
            {(s?.desks || [desk]).map(slug=><option key={slug}>{slug}</option>)}
          </select>}
          <input type="search" value={handle} onChange={e=>setHandle(e.target.value)} placeholder="账号精确查询" aria-label="账号" maxLength={100}/>
          <button><Search/>查询</button>
          {(handle || search) && <button type="button" onClick={()=>{setHandle('');setSearch('');setOffset(0)}}>重置</button>}
        </form>
      </div>
      {query.data?.records.length ? <div className="table-wrap"><table>
        <thead><tr>{columns.map(key=><th key={key}>{titles[key]}</th>)}</tr></thead>
        <tbody>{query.data.records.map((row,i)=><tr key={i}>{columns.map(key=>{
          const v=row[key]
          return <td key={key}>{key==='expires_at' && v==null ? '长期有效' :
            key.endsWith('_at') ? time(Number(v)) : key==='gap' && v ? <a href={'#tasks?q='+encodeURIComponent(v)}>{v}</a> :
            key==='commit_sha' && v ? <span className="mono" title={String(v)}>{String(v).slice(0,12)}</span> : v ?? '—'}</td>
        })}</tr>)}</tbody>
      </table></div> : <State {...query} empty retry={query.reload}/>}
      {query.data && <Pager {...query.data} setOffset={setOffset}/>}
    </section>
    <div className="panel padded stack"><h2>运维手册</h2>
      <p className="muted">此页只读。人工补分、追加证明和封禁需在维护窗口内执行。请在宿主机核实操作对象，完成变更后返回此页刷新核对。</p>
      <div className="toolbar">
        <a target="_blank" rel="noreferrer" href="https://github.com/Goldbach-Proofs/goldbach-web/blob/dev/docs/sqlite-3db-admin.md">业务记录修正 <ArrowUpRight/></a>
        <a target="_blank" rel="noreferrer" href="https://github.com/Goldbach-Proofs/goldbach-web/blob/dev/ops/compose/GB_ADMIN.md">宿主机运维与应急操作 <ArrowUpRight/></a>
      </div>
    </div>
  </div>
}
