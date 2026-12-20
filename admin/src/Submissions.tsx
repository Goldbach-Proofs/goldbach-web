import { useState } from 'react'
import { ChevronRight, Search, RefreshCw, Ban, ArrowUpRight } from 'lucide-react'
import { useConsole, useQuery } from './api'
import { JobMetrics } from './JobMetrics'
import { Badge, CopyButton, Details, Fields, Modal, num, Pager, State, time } from './ui'

const states = {
  queued: ['排队中','amber'], running: ['验证中','blue'], accepted: ['已通过','green'],
  rejected: ['未通过','red'], error: ['异常','red'], cancelled: ['已取消','gray'],
  superseded: ['已替代','gray'], completed:['已完成','green'], failed:['失败','red'],
} as const
const kinds: Record<string,string> = {prove:'证明',refute:'反驳',cut:'归约',check_statement:'检查命题',verify:'验证证明',assembly:'组装证明'}
interface Submission {
  id:string; state:string; desk:string; task_id:string; handle:string; model:string; kind:string
  elapsed_ms:number; points_awarded:number; created_at:number; started_at:number; finished_at:number
  priority:number; ci_backend:string; file_count:number; total_bytes:number; harness:string; module:string
  job?: {id:string}; manifest?: unknown; files?: unknown; ci_log?:string; ci_log_truncated?:boolean; diagnostic?:string
}
type Result = {submissions: Submission[]; total:number; offset:number; limit:number}
export type RecentSubmission = Pick<Submission, 'id'|'task_id'|'handle'|'state'|'created_at'>
const api = '/api/v1/console/submissions'
const duration = (ms:number) => ms ? ms<1000 ? ms+' ms' : (ms/1000).toFixed(1)+' s' : '—'
function Status({state}: {state:string}) {
  const [title,tone] = states[state as keyof typeof states] || [state,'gray']
  return <Badge tone={tone}>{title}</Badge>
}
function Task({row, open}: {row:Pick<Submission,'task_id'>; open:()=>void}) {
  return <button className="text-link task-ref" onClick={open} title={row.task_id}>{row.task_id}</button>
}
function Job({id}: {id:string}) {
  const job = useQuery('/api/v1/jobs/'+encodeURIComponent(id))
  const j = job.data
  if (!j) return <State {...job} retry={job.reload}/>
  return <div className="stack job-details">
    <div className="toolbar"><h2>CI 作业</h2><Status state={j.state}/><button className="ghost icon" onClick={job.reload} aria-label="刷新作业"><RefreshCw/></button></div>
    <Fields items={[
      ['作业 ID',<>{j.id}<CopyButton value={j.id}/></>],['任务类型',kinds[j.kind]||j.kind],
      ['调度后端',j.ci_backend], ['当前阶段',j.stage], ['执行节点',j.worker_id], ['尝试次数',j.attempts],
      ['开始时间',time(j.started_at)], ['结束时间',time(j.finished_at)],
    ]}/>
    <JobMetrics value={j.result?.ci_v4_metrics}
      batch={j.kind==='check_statement' && Array.isArray(j.payload?.statements) && j.payload.statements.length>1}/>
    {j.result && <Details title="作业结果" value={j.result}/>}
  </div>
}
export function SubmissionDetail({id, close}: {id:string; close:()=>void}) {
  const {user,isAdmin,go,notify,refresh,request} = useConsole()
  const path = '/api/v1/submissions/'+encodeURIComponent(id)
  const detail = useQuery<Submission>(path)
  const row = detail.data
  const [confirm, setConfirm] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function cancel() {
    if (busy) return
    setBusy(true)
    try {
      await request(path+'/cancel','POST',{})
      notify('提交已取消'); close(); refresh()
    } catch (e) {setError((e as Error).message); setBusy(false); setConfirm(false)}
  }
  return <Modal wide title="提交详情" onClose={()=>{if (!busy) close()}}>
    {!row ? <State {...detail} retry={detail.reload}/> : <div className="stack">
      <div className="toolbar"><Status state={row.state}/><span className="mono wrap">{row.id}</span><CopyButton value={row.id}/>
        <button className="ghost icon" onClick={detail.reload} aria-label="刷新详情"><RefreshCw/></button></div>
      <Fields items={[
        ['任务',<button className="text-link" onClick={()=> go('tasks?q='+encodeURIComponent(row.task_id))}>{row.task_id}<ArrowUpRight/></button>],
        ['提交者',row.handle], ['研究桌',row.desk], ['类型',kinds[row.kind]||row.kind], ['模型',row.model||'—'], ['工具',row.harness||'—'],
        ['验证耗时',duration(row.elapsed_ms)], ['得分',row.points_awarded], ['提交时间',time(row.created_at)],
        ['队列',row.priority>0?'优先':'普通'], ['模块',row.module], ['文件',row.file_count+' 个 · '+num(row.total_bytes)+' B'],
      ]}/>
      {row.diagnostic && <section><h2>诊断信息</h2><pre>{row.diagnostic}</pre></section>}
      {row.ci_log && <Details title={'验证日志'+(row.ci_log_truncated?'（末尾节选）':'')} value={row.ci_log}/>}
      {!!row.manifest && <Details title="验证清单" value={row.manifest}/>}
      {!!row.files && <Details title="提交文件" value={row.files}/>}
      {row.job && <Job id={row.job.id}/>}
      {error && <div role="alert" className="error">{error}</div>}
      {(isAdmin || (user.handle===row.handle && user.scopes.includes('submit'))) && ['queued','running'].includes(row.state) &&
        <div className="modal-actions">{confirm ? <>
          <span>确认取消此提交及其排队或运行中的作业？</span>
          <button onClick={()=>setConfirm(false)} disabled={busy}>返回</button>
          <button className="danger" disabled={busy} onClick={cancel}>确认取消</button>
        </> : <button className="danger" onClick={()=>setConfirm(true)}><Ban/>取消提交</button>}</div>}
    </div>}
  </Modal>
}

export function Recent({rows}: {rows?:RecentSubmission[]}) {
  // During a rolling deployment an older server can still return the full overview.
  const query = useQuery<Result>(rows ? null : api+'?limit=5')
  const entries = rows ?? query.data?.submissions
  const [selection,setSelection] = useState('')
  return <section className="panel recent">
    <div className="panel-head"><h2>最近提交</h2><a className="more" href="#submissions">查看全部<ChevronRight/></a></div>
    {!entries?.length ? <State {...query} retry={query.reload} empty/> :
      <div className="table-wrap"><table><thead><tr><th>任务 ID</th><th>提交者</th><th>状态</th><th>提交时间</th></tr></thead>
        <tbody>{entries.map(r=><tr key={r.id}><td><Task row={r} open={()=>setSelection(r.id)}/></td>
          <td>{r.handle}</td><td><Status state={r.state}/></td><td className="muted">{time(r.created_at).slice(5,16)}</td></tr>)}</tbody></table></div>}
    {selection && <SubmissionDetail id={selection} close={()=>setSelection('')}/>}
  </section>
}

function SubmissionList() {
  const url = new URLSearchParams(location.hash.split('?')[1])
  const {isAdmin} = useConsole()
  const initial = {state:url.get('state')||'', desk:url.get('desk')||'', handle:url.get('handle')||'', task_id:url.get('task_id')||''}
  const [filters,setFilters] = useState(initial)
  const [params,setParams] = useState(initial)
  const [offset,setOffset] = useState(0)
  const [detail,setDetail] = useState('')
  const [job,setJob] = useState('')
  const [jobId,setJobId] = useState('')
  const query = useQuery<Result>(api+'?'+new URLSearchParams({...params, offset:String(offset),limit:'25'}))
  const list = query.data
  function apply(next:typeof filters) {setOffset(0); setFilters(next); setParams(next)}
  return <div className="stack">
    <section className="panel">
      <div className="panel-head"><h2>{isAdmin ? '全部提交' : '公开提交'}</h2>
        <form className="toolbar" onSubmit={e=>{e.preventDefault();if(jobId.trim()) setJob(jobId.trim())}}>
          <input placeholder="输入作业 ID" value={jobId} onChange={e=>setJobId(e.target.value)} required aria-label="作业 ID"/>
          <button>查询作业</button>
        </form>
      </div>
      <form className="toolbar padded" onSubmit={e=>{e.preventDefault();apply(filters)}}>
        <select value={filters.state} aria-label="验证状态" onChange={e=>apply({...filters,state:e.target.value})}>
          <option value="">全部状态</option>
          {Object.entries(states).slice(0,7).map(([id,[label]])=><option key={id} value={id}>{label}</option>)}
        </select>
        {([['task_id','任务 ID'],['handle','提交者'],['desk','研究桌标识']] as const).map(([field, name])=>
          <input key={field} aria-label={name} value={filters[field]} placeholder={name+'（精确）'} onChange={e=>setFilters({...filters,[field]:e.target.value})}/>)}
        <button className="primary"><Search/>查询</button><button type="button" onClick={()=>apply({state:'',desk:'',handle:'',task_id:''})}>重置</button>
      </form>
      {!list?.submissions.length ? <State loading={query.loading} error={query.error} empty retry={query.reload}/> :
        <div className="table-wrap"><table><thead><tr><th>任务 / 研究桌</th><th>状态</th><th>提交者</th><th>模型 / 工具</th><th>调度</th><th>耗时</th><th>分数</th><th>提交时间</th><th/></tr></thead>
          <tbody>{list.submissions.map(r=><tr key={r.id}>
            <td><Task row={r} open={()=>setDetail(r.id)}/><small className="subline">{r.desk} · {kinds[r.kind] || r.kind}</small></td>
            <td><Status state={r.state}/></td><td>{r.handle}</td><td>{r.model||'—'}<small className="subline">{r.harness}</small></td>
            <td>{r.ci_backend||'—'} {r.priority>0 && <Badge tone="purple">优先</Badge>}</td><td>{duration(r.elapsed_ms)}</td><td>{r.points_awarded}</td>
            <td>{time(r.created_at).slice(5)}</td><td><button onClick={()=>setDetail(r.id)}>详情</button></td>
          </tr>)}</tbody></table></div>}
      {list && <Pager {...list} setOffset={setOffset}/>}
    </section>
    {job && <Modal title="作业查询" onClose={()=>setJob('')}><Job id={job}/></Modal>}
    {detail && <SubmissionDetail id={detail} close={()=>setDetail('')}/>}
  </div>
}

interface QueueJob {
  id: string; target_id: string; desk: string; kind: string; state: string; stage: string
  ci_backend: string; attempts: number; created_at: number
}
function JobList() {
  const url = new URLSearchParams(location.hash.split('?')[1])
  const [filters,setFilters] = useState({state:url.get('state')||'',kind:'',ci_backend:''})
  const [offset,setOffset] = useState(0)
  const [job,setJob] = useState(url.get('job_id')||'')
  const [sub,setSub] = useState('')
  const [id,setId] = useState('')
  const params = new URLSearchParams({...filters, offset:String(offset)})
  const query = useQuery<{jobs:QueueJob[];total:number;limit:number;offset:number}>('/api/v1/console/jobs?'+params)
  function filter(key:string,value:string) {setFilters({...filters,[key]:value}); setOffset(0)}
  return <section className="panel">
    <div className="panel-head">
      <div className="toolbar">
        <select value={filters.state} aria-label="作业状态" onChange={e=>filter('state',e.target.value)}>
          <option value="">全部状态</option><option value="active">处理中</option>
          <option value="queued">排队中</option><option value="running">运行中</option>
          <option value="completed">已完成</option><option value="failed">失败</option><option value="cancelled">已取消</option>
        </select>
        <select value={filters.kind} aria-label="作业类型" onChange={e=>filter('kind',e.target.value)}>
          <option value="">全部类型</option><option value="verify">验证证明</option>
          <option value="check_statement">检查命题</option><option value="assembly">组装证明</option>
        </select>
        <select value={filters.ci_backend} aria-label="调度后端" onChange={e=>filter('ci_backend',e.target.value)}>
          <option value="">全部后端</option><option value="v4">CI v4</option><option value="v3">CI v3</option>
        </select>
      </div>
      <form className="toolbar" onSubmit={e=>{e.preventDefault();if(id.trim()) setJob(id.trim())}}>
        <input placeholder="输入作业 ID" value={id} onChange={e=>setId(e.target.value)} required aria-label="作业 ID"/>
        <button>查询作业</button>
      </form>
    </div>
    {query.data?.jobs.length ? <div className="table-wrap"><table>
      <thead><tr><th>作业 ID / 研究桌</th><th>类型</th><th>状态</th><th>阶段</th><th>后端</th><th>尝试</th><th>创建时间</th><th/></tr></thead>
      <tbody>{query.data.jobs.map(j=><tr key={j.id}>
        <td><button className="text-link task-ref mono" title={j.id} onClick={()=>setJob(j.id)}>{j.id}</button><small className="subline">{j.desk}</small></td>
        <td>{kinds[j.kind]||j.kind}</td><td><Status state={j.state}/></td><td>{j.stage}</td><td>{j.ci_backend}</td><td>{j.attempts}</td>
        <td>{time(j.created_at).slice(5)}</td><td><div className="actions"><button onClick={()=>setJob(j.id)}>详情</button>
          {j.kind==='verify' && <button className="ghost" onClick={()=>setSub(j.target_id)}>关联提交</button>}</div></td>
      </tr>)}</tbody>
    </table></div> : <State {...query} empty retry={query.reload}/>}
    {query.data && <Pager {...query.data} setOffset={setOffset}/>}
    {job && <Modal title="作业查询" onClose={()=>setJob('')}><Job id={job}/></Modal>}
    {sub && <SubmissionDetail id={sub} close={()=>setSub('')}/>}
  </section>
}

export default function Submissions() {
  const jobs = new URLSearchParams(location.hash.split('?')[1]).get('view')==='jobs'
  const {go} = useConsole()
  return <div className="stack">
    <div className="actions">
      <button className={jobs ? '' : 'primary'} onClick={()=>go('submissions')}>证明提交</button>
      <button className={jobs ? 'primary' : ''} onClick={()=>go('submissions?view=jobs')}>CI 作业队列</button>
    </div>
    {jobs ? <JobList/> : <SubmissionList/>}
  </div>
}
