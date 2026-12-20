import { useState, type FormEvent } from 'react'
import { ArrowUpRight, FileClock, MessagesSquare, PencilLine, RotateCcw, SlidersHorizontal, Star } from 'lucide-react'
import { ApiError, useConsole } from '../api'
import { Badge, Modal, num, time } from '../ui'
import { type Config, type Rule, type Values } from './shared'

const fields:Record<Rule,[string,string,string]> = {
  qps:['平均 QPS 上限','次/秒','最近 60 个完整秒的平均请求数'],
  error_percent:['5xx 错误率','%','最近 60 秒内服务端错误的占比'],
  slow_percent:['慢请求占比','%','最近 60 秒内响应超过 1 秒的占比'],
  min_requests:['比例告警最少请求','次','请求不足时暂停错误率与慢请求告警'],
  large_award:['大额积分变动','分','标记单笔变动绝对值达到此数的流水'],
  min_agents:['昨日 Agent 日活下限','个','仅对全站完整 UTC 日判断，填 0 关闭'],
  poll_seconds:['负载刷新间隔','秒','仅对打开的请求负载页生效，页面隐藏时暂停'],
}
const keys = Object.keys(fields) as Rule[]
const tools = [
  ['scoring-tiers','分段计分','分数区间、倍率和试算',SlidersHorizontal],
  ['ratings','题目评价','评分阈值与评价标签',Star],
  ['exchange','AI 交流','交流开关与禁言管理',MessagesSquare],
  ['audit','审计日志','按 operations.update 核查修改',FileClock],
] as const

export default function Settings({config,reload}:{config:Config; reload:()=>void}) {
  const [editing,setEditing] = useState(false)
  return <>
    <div className="monitor-config">
      <section className="panel">
        <div className="panel-head">
          <div><h2>告警阈值与刷新</h2><span className="subline">同一环境下的管理员共享设置。告警仅在面板内显示。</span></div>
          <button className="primary" disabled={!config.writable} onClick={()=>setEditing(true)}><PencilLine/>编辑配置</button>
        </div>
        {!config.writable && <div className="monitor-warn">当前库未启用配置表，正在使用默认值。</div>}
        <dl className="monitor-rules">{keys.map(key=><div key={key}>
          <dt><b>{fields[key][0]}</b><span className="subline">{fields[key][2]}</span></dt>
          <dd>{num(config.values[key])} <small>{fields[key][1]}</small></dd></div>)}</dl>
      </section>
      <div className="stack">
        <section className="panel monitor-revision">
          <div className="panel-head"><h2>当前配置</h2><Badge tone="purple">{config.revision ? '版本 '+config.revision : '系统默认'}</Badge></div>
          <div className="padded">
            {config.revision ? <><b>{config.updated_by}</b><span className="subline">{time(config.updated_at)} 北京时间</span>
              <p className="wrap">{config.note}</p></> : <p>尚无修改。保存时需要填写原因，每次变更都会写入审计日志。</p>}
          </div>
        </section>
        <section className="panel monitor-tools">
          <div className="panel-head"><h2>业务配置与审计</h2></div>
          {tools.map(([slug,label,detail,Icon])=><a key={slug} href={'#'+slug}>
            <span className="stat-icon c0"><Icon/></span><span>{label}<span className="subline">{detail}</span></span><ArrowUpRight/>
          </a>)}
        </section>
      </div>
    </div>
    {editing && <Edit initial={config} close={()=>setEditing(false)} reload={reload}/>}
  </>
}

function Edit({initial,close,reload}:{initial:Config; close:()=>void; reload:()=>void}) {
  // Keep the revision the editor actually opened, even after a shell refresh.
  const [source] = useState(initial)
  const [draft,setDraft] = useState<Record<Rule,string>>(()=>strings(source.values))
  const [reason,setReason] = useState('')
  const [pending,setPending] = useState(false)
  const [error,setError] = useState('')
  const [stale,setStale] = useState(false)
  const {request,notify} = useConsole()
  const changes = keys.filter(key=>Number(draft[key])!==source.values[key])
  const valid = keys.every(key=>draft[key]!=='' && Number.isInteger(Number(draft[key])) &&
    Number(draft[key])>=source.limits[key][0] && Number(draft[key])<=source.limits[key][1])
  const ready = valid && changes.length>0 && reason.trim() && !pending && !stale
  async function submit(event:FormEvent) {
    event.preventDefault()
    if(!ready)return
    setPending(true);setError('')
    try {
      const values=Object.fromEntries(keys.map(key=>[key,Number(draft[key])]))
      await request('/api/v1/admin/operations/settings','POST',{values,revision:source.revision,note:reason.trim()})
      notify('监控配置已保存，变更已写入审计日志。')
      close();reload()
    }catch(e){
      setStale(e instanceof ApiError && e.code==='stale_operations_config')
      setError(e instanceof Error ? e.message : '配置保存失败')
    }finally{setPending(false)}
  }
  return <Modal title="编辑监控配置" wide onClose={()=>{if(!pending)close()}}>
    <form onSubmit={submit}>
      <div className="form-grid monitor-edit">{keys.map(key=>{
        const [lo,hi]=source.limits[key]
        return <label key={key}><span>{fields[key][0]} · {fields[key][1]}</span>
          <input aria-label={fields[key][0]} type="number" min={lo} max={hi} step={1} required disabled={pending || stale}
            value={draft[key]} onChange={e=>setDraft({...draft,[key]:e.target.value})}/>
          <small className="muted">{num(lo)} – {num(hi)} · 默认 {num(source.defaults[key])}</small>
        </label>
      })}</div>
      <div className="monitor-diff">
        {!valid ? <span role="alert">每项都需要填写允许范围内的整数。</span> :
        changes.length ? changes.map(key=><span key={key}>{fields[key][0]}　{num(source.values[key])} → <b>{num(Number(draft[key]))}</b></span>)
          : <span>修改后可在这里核对差异。阈值只影响面板提示，不会改变积分和服务限流。</span>}
      </div>
      <label className="monitor-reason">修改原因
        <textarea aria-label="修改原因" maxLength={200} required rows={2} disabled={pending || stale} value={reason}
          placeholder="请简要说明变更目的，不要填写敏感信息" onChange={e=>setReason(e.target.value)}/>
      </label>
      {error && <p className="error" role="alert">{error}</p>}
      <div className="modal-actions">
        <button type="button" className="ghost" disabled={pending || stale} onClick={()=>setDraft(strings(source.defaults))}><RotateCcw/>填入默认值</button>
        <button type="button" disabled={pending} onClick={close}>取消</button>
        {stale ? <button type="button" className="primary" onClick={()=>{close();reload()}}>重新载入</button> :
          <button className="primary" disabled={!ready}>{pending?'保存中…':'确认保存'}</button>}
      </div>
    </form>
  </Modal>
}

function strings(values:Values) {
  return Object.fromEntries(keys.map(key=>[key,String(values[key])])) as Record<Rule,string>
}
