import { useId, useState, type ReactNode } from 'react'
import { Search } from 'lucide-react'
import { num, time } from '../ui'

export const base = '/api/v1/console/operations/'
export type Filters = {range:string; handle:string; setHandle:(value:string)=>void}
export type Rule = 'qps' | 'error_percent' | 'slow_percent' | 'min_requests' | 'large_award' | 'min_agents' | 'poll_seconds'
export type Values = Record<Rule,number>
export type Config = {
  values:Values; defaults:Values; limits:Record<Rule,[number,number]>; writable:boolean
  updated_by:string; updated_at:number|null; note:string; revision:number
}

export const fmt = (n:number|null|undefined) => n == null ? '—' : num(n)
export const signed = (n:number) => (n>0 ? '+' : '') + num(n)
export const percent = (n:number,total:number) => total ? num(Math.round(10000*n/total)/100)+'%' : '—'

export function TimeNote({stamp, children}:{stamp:number; children:ReactNode}) {
  return <div className="monitor-foot"><span>{children}</span><span>更新于 {time(stamp)} 北京时间</span></div>
}

export function HandleSearch({handle, setHandle}:Pick<Filters,'handle'|'setHandle'>) {
  const [draft,setDraft] = useState(handle)
  return <form className="monitor-search" onSubmit={e=>{e.preventDefault();setHandle(draft.trim())}}>
    <input type="search" maxLength={100} aria-label="精确查询账号" placeholder="输入完整账号" value={draft}
      onChange={e=>setDraft(e.target.value)}/>
    <button type="submit"><Search/>查询</button>
    {(draft || handle) && <button type="button" className="ghost" onClick={()=>{setHandle('');setDraft('')}}>重置</button>}
  </form>
}

export function Segments<T extends string>({options,value,change,label}:{
  options:Record<T,string>; value:T; change:(v:T)=>void; label:string
}) {
  return <div className="segmented" role="group" aria-label={label}>
    {(Object.keys(options) as T[]).map(x=><button key={x} aria-pressed={value===x} onClick={()=>change(x)}>{options[x]}</button>)}
  </div>
}

type Line = {label:string; values:(number|null)[]}
const tones = ['#5c50e6','#099d89']
const tick = (n:number) => n>=1000000 ? num(n/1000000)+'M' : n>=1000 ? num(n/1000)+'k' : num(n)

// The same plot serves UTC day reports and closed-second request samples.
// A gap in coverage breaks the trace. It must never draw a false zero.
export function Trend({labels,series,focus,onFocus,compact=false}:{
  labels:string[]; series:Line[]; focus:number; onFocus:(i:number)=>void; compact?:boolean
}) {
  const id = useId()
  const numbers = series.flatMap(line=>line.values.filter((v):v is number=>v!=null))
  if (!numbers.length) return <div className="query-state monitor-empty">这个区间还没有可用样本</div>
  const lo = Math.min(0,...numbers)
  const hi = Math.max(0,...numbers)
  const scale = (hi-lo || 4)/4
  const power = 10**Math.floor(Math.log10(scale))
  const step = ([1,2,2.5,5,10].find(x=>x*power>=scale) || 10) * power
  const min = Math.floor(lo/step)*step
  const divisions = Math.max(1,Math.ceil((hi-min)/step))
  const max = min+step*(hi===lo ? 4 : divisions)
  const width=800, height=192
  const x = (i:number) => labels.length===1 ? width/2 : i*width/(labels.length-1)
  const y = (n:number) => (max-n)/(max-min)*height
  const index = Math.max(0,Math.min(labels.length-1,focus))
  const pct = (i:number) => x(i)*100/width+'%'
  const ticks = Array.from({length:Math.round((max-min)/step)+1},(_,i)=>min+i*step)
  const tickCount = Math.min(labels.length,compact?5:7)
  const xLabels = compact && labels.length===300 ? [0,60,120,180,240,299] :
    Array.from({length:tickCount},(_,i)=>Math.round(i*(labels.length-1)/Math.max(1,tickCount-1)))
  const selected = series.map(({label,values})=>label+' '+fmt(values[index])).join('，')
  return <div className="monitor-plot">
    <div className="monitor-legend"><strong>{labels[index]}</strong>{series.map(({label,values},i)=>
      <span key={label}><i style={{background:tones[i]}}/>{label} <b>{fmt(values[index])}</b></span>)}</div>
    <div className="monitor-graph" role="slider" tabIndex={0} aria-label="趋势采样点" aria-valuemin={0}
      aria-valuemax={labels.length-1} aria-valuenow={index} aria-valuetext={labels[index]+'，'+selected}
      onKeyDown={e=>{
        const keys:Record<string,number>={ArrowLeft:index-1,ArrowRight:index+1,Home:0,End:labels.length-1}
        if(Object.hasOwn(keys,e.key)){e.preventDefault();onFocus(Math.max(0,Math.min(labels.length-1,keys[e.key])))}
      }}
      onPointerMove={e=>{if(e.pointerType==='mouse') {
        const rect=e.currentTarget.getBoundingClientRect()
        onFocus(Math.round((e.clientX-rect.left)/rect.width*(labels.length-1)))
      }}}
      onClick={e=>{const r=e.currentTarget.getBoundingClientRect();onFocus(Math.round((e.clientX-r.left)/r.width*(labels.length-1)))}}>
      {ticks.map(n=><span key={n} className="monitor-y" style={{top:y(n)*100/height+'%'}}>{tick(n)}</span>)}
      <svg viewBox={'0 0 '+width+' '+height} aria-hidden="true" preserveAspectRatio="none">
        <defs><linearGradient id={id} x2="0" y2="100%"><stop stopColor={tones[0]} stopOpacity=".15"/>
          <stop offset="100%" stopColor={tones[0]} stopOpacity=".015"/></linearGradient></defs>
        {ticks.map(n=><line key={n} x2={width} y1={y(n)} y2={y(n)} stroke={n===0?'#d8ddea':'#e9ecf3'} strokeDasharray={n===0?undefined:'4 4'}/>)}
        {series.map(({values,label},i)=>{
          const parts:number[][]=[]
          values.forEach((v,j)=>{if(v!=null){if(values[j-1]==null)parts.push([]);parts.at(-1)!.push(j)}})
          return parts.map(part=>{
            const path=part.map((j,k)=>(k?'L':'M')+x(j)+','+y(values[j]!)).join(' ')
            return <g key={label+part[0]}>
              {!i && <path fill={'url(#'+id+')'} d={path+' L'+x(part.at(-1)!)+','+y(0)+' L'+x(part[0])+','+y(0)+' Z'}/>}
              <path fill="none" stroke={tones[i]} strokeWidth={compact?1.8:2.6} strokeLinejoin="round" vectorEffect="non-scaling-stroke" d={path}/>
            </g>
          })
        })}
      </svg>
      <span className="monitor-cursor" style={{left:pct(index)}}/>
      {series.map(({label,values},i)=>values.map((v,j)=>v!=null && (j===index || !compact && (labels.length<=14 || (values[j-1]==null && values[j+1]==null))) &&
        <i className={j===index?'active':''} key={label+j} style={{left:pct(j),top:y(v)*100/height+'%',background:tones[i]}}/>))}
      {xLabels.map((j,i)=><span key={j} className={'monitor-x'+(i%2 && i!==xLabels.length-1?' secondary':'')}
        style={{left:pct(j)}}>{labels[j]}</span>)}
    </div>
  </div>
}
