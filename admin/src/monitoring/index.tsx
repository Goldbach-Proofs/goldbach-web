import { useState } from 'react'
import { ChartNoAxesCombined, Gauge, ReceiptText, SlidersHorizontal } from 'lucide-react'
import { useQuery } from '../api'
import { State } from '../ui'
import { base, type Config, Segments } from './shared'
import ActivityReport from './ActivityReport'
import PointReport from './PointReport'
import RequestLoad from './RequestLoad'
import Settings from './Settings'
import './monitoring.css'

const tabs = [
  ['activity','访问与活跃',ChartNoAxesCombined], ['points','积分流水',ReceiptText],
  ['load','请求负载',Gauge], ['settings','监控配置',SlidersHorizontal],
] as const
type Tab = typeof tabs[number][0]

export default function Monitoring() {
  const [tab, setTab] = useState<Tab>('activity')
  const [range, setRange] = useState('7d')
  const [handle, setHandle] = useState('')
  const config = useQuery<Config>(base+'settings')
  const filters = {range, handle, setHandle}
  const key = range+'/'+handle
  return <div className="monitor stack">
    <div className="monitor-nav">
      <div role="group" aria-label="运营监控视图">
        {tabs.map(([id,label,Icon])=><button className="ghost" key={id} aria-pressed={id===tab}
          onClick={()=>setTab(id)}><Icon/>{label}</button>)}
      </div>
      {(tab==='activity' || tab==='points') && <div className="actions"><span className="monitor-hint">UTC 自然日 · 北京 08:00 换日</span>
        <Segments label="统计范围" options={{'7d':'7 天','14d':'14 天','30d':'30 天'}} value={range} change={setRange}/>
      </div>}
    </div>
    {config.error && <div className="monitor-warn" role="alert">监控配置读取失败，阈值提醒已暂停。<button onClick={config.reload}>重新读取</button></div>}
    {tab==='activity' && <ActivityReport key={key} {...filters} minimum={config.data?.values.min_agents}
      drill={name=>{setHandle(name);setTab('points')}}/>}
    {tab==='points' && <PointReport {...filters}/>}
    {tab==='load' && <RequestLoad values={config.data?.values} configure={()=>setTab('settings')}/>}
    {tab==='settings' && (config.data
      ? <Settings config={config.data} reload={config.reload}/>
      : <State {...config} retry={config.reload}/>)}
  </div>
}
