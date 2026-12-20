import { useEffect, useState } from 'react'
import { Activity, AlertTriangle, ArrowUpRight, Gauge, Siren, Timer } from 'lucide-react'
import { useQuery } from '../api'
import { routeLabels } from '../Operations'
import { Stat } from '../Overview'
import { Badge, num, State } from '../ui'
import { base, fmt, percent, TimeNote, Trend, type Values } from './shared'

type Sample = {requests:number; failed:number; slow:number; limited:number}
type Summary = Sample & {client_errors:number; qps:number|null}
type Window = {
  generated_at:number; seconds:number; recent:Summary; qps_10s:number|null; peak_qps:number|null
  series:Sample[]; routes:(Summary & {group:string})[]
}

function warnings(recent:Summary, values:Values) {
  const messages:string[]=[]
  if(recent.qps!=null && recent.qps>=values.qps)messages.push('平均 QPS 达到 '+num(values.qps))
  if(recent.requests>=values.min_requests){
    if(recent.failed*100>=values.error_percent*recent.requests)messages.push('5xx 比例达到 '+values.error_percent+'%')
    if(recent.slow*100>=values.slow_percent*recent.requests)messages.push('慢请求比例达到 '+values.slow_percent+'%')
  }
  return messages
}

export default function RequestLoad({values,configure}:{values?:Values; configure:()=>void}) {
  const [live,setLive] = useState(true)
  const [focus,setFocus] = useState<number>()
  const {data,error,loading,reload} = useQuery<Window>(base+'load')
  const interval = values?.poll_seconds
  useEffect(()=>{
    if(!live || !interval || loading || error)return
    const timer = setInterval(()=>{
      if(!document.hidden && !document.querySelector('dialog[open]')){setFocus(undefined);reload()}
    },interval*1000)
    return ()=>clearInterval(timer)
  },[interval,live,loading,error,reload])
  if(!data) return <State loading={loading} error={error} retry={reload}/>
  const {seconds,recent,series,routes} = data
  const alarms = values ? warnings(recent,values) : []
  const labels = series.map((_,i)=>'-'+(series.length-i)+'s')
  const enough = values && recent.requests>=values.min_requests
  return <>
    <div className="monitor-toolbar">
      <div className="actions"><Badge tone={seconds<60?'amber':'green'}>{seconds<60?'采样中':'已采样'}</Badge>
        <span>本进程 · 最近 {seconds} 秒</span></div>
      <label className="auto"><input type="checkbox" checked={live && !!interval} disabled={!interval}
        onChange={e=>{setLive(e.target.checked);if(e.target.checked)reload()}}/>
        {interval?'每 '+interval+' 秒刷新':'未启用自动刷新'}</label>
    </div>
    {alarms.length>0 && <div className="monitor-warn" role="alert"><Siren/>{alarms.join(' · ')}
      <button onClick={configure}>查看阈值</button></div>}
    <div className="stats">
      <Stat label="平均 QPS" icon={Gauge} value={fmt(recent.qps)} foot={'最近 '+Math.min(seconds,10)+' 秒均值 '+fmt(data.qps_10s)}/>
      <Stat label="每秒峰值" icon={Activity} color={1} value={fmt(data.peak_qps)} foot={'最近 '+series.length+' 秒内'}/>
      <Stat label="5xx 错误率" icon={AlertTriangle} color={3} value={percent(recent.failed,recent.requests)}
        foot={num(recent.failed)+' 次服务端错误'}/>
      <Stat label="慢请求占比" icon={Timer} color={2} value={percent(recent.slow,recent.requests)}
        foot={num(recent.slow)+' 次超过 1 秒'}/>
    </div>
    <div className="monitor-pair">
      <section className="panel monitor-chart">
        <div className="panel-head"><h2>每秒请求数</h2><Badge>最近 5 分钟</Badge></div>
        <Trend labels={labels} focus={focus??series.length-1} onFocus={setFocus} compact
          series={[{label:'请求',values:series.map(s=>s.requests)}, {label:'5xx',values:series.map(s=>s.failed)}]}/>
      </section>
      <section className="panel monitor-side">
        <div className="panel-head"><h2>响应概况</h2><Badge>最近 {seconds} 秒</Badge></div>
        <dl>
          <div><dt>请求量</dt><dd>{num(recent.requests)}</dd></div>
          <div><dt>4xx（含 429）</dt><dd>{num(recent.client_errors)}</dd></div>
          <div><dt>429 限流</dt><dd>{num(recent.limited)}</dd></div>
          <div><dt>5xx 服务异常</dt><dd>{num(recent.failed)}</dd></div>
          <div><dt>响应超过 1 秒</dt><dd>{num(recent.slow)}</dd></div>
        </dl>
        <p className="monitor-hint">{values && !enough ? '满 '+num(values.min_requests)+' 次请求后判断错误率与慢请求占比。' :
          values ? '按近期样本判断阈值。' : '尚未载入监控配置。'} <button className="text-link" onClick={configure}>查看设置</button></p>
      </section>
    </div>
    <section className="panel">
      <div className="panel-head"><h2>路由负载</h2>
        <div className="actions"><a href="#runtime">运行监控 <ArrowUpRight/></a><a href="#traffic">流量与计费 <ArrowUpRight/></a></div></div>
      {routes.length>0 ? <div className="table-wrap"><table aria-label="路由负载">
        <thead><tr><th>路由组</th><th>请求数</th><th>占比</th><th>平均 QPS</th><th>4xx</th><th>429</th><th>5xx</th><th>慢请求</th></tr></thead>
        <tbody>{routes.map(r=><tr key={r.group}><td><b>{routeLabels[r.group]||r.group}</b></td>
          <td data-label="请求数">{num(r.requests)}</td><td data-label="占比"><span className="monitor-rate"><progress value={r.requests} max={recent.requests}/>
            {percent(r.requests,recent.requests)}</span></td>
          <td data-label="平均 QPS">{fmt(r.qps)}</td><td data-label="4xx">{num(r.client_errors)}</td><td data-label="429">{num(r.limited)}</td>
          <td data-label="5xx">{r.failed ? <Badge tone="red">{num(r.failed)}</Badge> : 0}</td><td data-label="慢请求">{num(r.slow)}</td>
        </tr>)}</tbody>
      </table></div> : <div className="query-state">{seconds?'当前窗口没有请求':'等待首个完整采样秒'}</div>}
    </section>
    <TimeNote stamp={data.generated_at}>按当前进程发送响应状态的时间计数，仅含完整秒。重启后重新采样，不含 CDN 命中和本监控页的采样请求。</TimeNote>
  </>
}
