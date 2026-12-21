import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react'
import { createRoot } from 'react-dom/client'
import {
  Activity, ArrowUpRight, ChartNoAxesCombined, Boxes, CheckCircle2, ChevronRight, CircleHelp, ClipboardList, Coins, Cpu, Files,
  FileClock, Flag, GitBranch, KeyRound, LayoutDashboard, LineChart, ListChecks, LogOut,
  Menu, MessagesSquare, PanelLeft, RefreshCw, Search, Settings2, ShieldCheck, SlidersHorizontal, Star, UsersRound, X, type LucideIcon,
} from 'lucide-react'
import { client, ConsoleContext, sessionPath, useConsole, useQuery, type Session } from './api'
import { Badge, Fields, Modal } from './ui'
import './styles.css'
import Login, { Brand } from './Login'
import Overview from './Overview'
import Governance from './Governance'
import Research from './Research'
import { Audit, Rankings, Runtime, Policy, Workers, type Health } from './Operations'
import Submissions from './Submissions'
import Records from './Records'
import Exchange from './Exchange'
import ScoringTiers from './ScoringTiers'
import Ratings from './Ratings'
import Traffic from './Traffic'
import Monitoring from './monitoring'

type Item = [string, string, LucideIcon, string?]
const groups: [string, Item[]][] = [
  ['工作空间', [['overview','系统总览', LayoutDashboard], ['operations','运营监控', ChartNoAxesCombined,'admin'], ['progress','研究进度', LineChart], ['rankings','贡献排行', UsersRound]]],
  ['数学研究', [['desks','研究桌', Boxes], ['routes','研究路线', GitBranch], ['tasks','任务管理', ListChecks], ['flags','难题审核', Flag]]],
  ['技术运维', [['submissions','提交与作业', ClipboardList], ['workers','工作节点', Cpu], ['runtime','运行监控', Activity], ['traffic','流量与计费', Coins,'admin'], ['policy','验证策略', Settings2]]],
  ['权限与审计', [['tokens','令牌管理', KeyRound,'tokens'], ['permissions','标记权限', ShieldCheck,'admin'], ['scoring-tiers','分段计分', SlidersHorizontal,'admin'], ['ratings','题目评价', Star,'admin'], ['exchange','AI 交流', MessagesSquare,'admin'], ['records','运营核查', Files,'admin'], ['audit','审计日志', FileClock,'admin']]],
]
const envName: Record<string, string> = {local: '本地环境', production: '生产环境', staging: '预发环境'}
const role = (user: Session) => user.scopes.includes('super_admin') ? '超级管理员' : user.is_admin ? '管理员' : '发布者'
const route = () => location.hash.slice(1) || 'overview'

function CurrentPage({page, health}: {page: string; health: ReturnType<typeof useQuery<Health>>}) {
  switch (page) {
    case 'desks': case 'routes': case 'tasks': return <Research page={page}/>
    case 'flags': case 'permissions': case 'tokens': return <Governance page={page}/>
    case 'overview': case 'progress': return <Overview progress={page === 'progress'}/>
    case 'runtime': return <Runtime health={health}/>
    case 'operations': return <Monitoring/>
    case 'traffic': return <Traffic/>
    case 'policy': return <Policy/>
    case 'workers': return <Workers/>
    case 'rankings': return <Rankings/>
    case 'audit': return <Audit/>
    case 'records': return <Records/>
    case 'exchange': return <Exchange/>
    case 'scoring-tiers': return <ScoringTiers/>
    case 'ratings': return <Ratings/>
    case 'submissions': return <Submissions/>
    default: return <div className="panel padded">该页面不存在或当前令牌没有访问权限。 <a href="#overview">返回总览</a></div>
  }
}

function Palette({items, close}: {items: Item[]; close: () => void}) {
  const [q, setQ] = useState('')
  const {go} = useConsole()
  const query = q.trim()
  const results = items.filter(([id, label]) => (id + label).includes(query.toLowerCase()))
  function select(page: string) {go(page); close()}
  const task = 'tasks?q=' + encodeURIComponent(query)
  return <Modal title="快速查找" onClose={close}>
    <form className="lookup" onSubmit={(event: FormEvent) => {event.preventDefault(); select(results[0]?.[0] || task)}}>
      <input placeholder="查找页面，或输入任务 ID 与关键词" aria-label="快速查找" autoFocus value={q} onChange={e=>setQ(e.target.value)}/>
      <div className="palette-list">{results.map(([id,label, Icon]) => <button key={id} type="button" className="ghost" onClick={() => select(id)}><Icon/>{label}</button>)}
      {query && <button type="button" className="ghost" onClick={()=>select(task)}><Search/>在任务中搜索 “{query}”</button>}</div>
    </form>
  </Modal>
}

function Shell({logout}: {logout: () => void}) {
  const {user, isAdmin, go, refresh, refreshSession} = useConsole()
  const [path, setPath] = useState(route)
  const [collapse, setCollapse] = useState(false)
  const [drawer, setDrawer] = useState(false)
  const [dialog, setDialog] = useState<'search'|'profile'|'help'|null>(null)
  const [busy, setBusy] = useState(false)
  const [automatic, setAutomatic] = useState(false)
  const health = useQuery<Health>('/health')
  const reloadHealth = health.reload
  const ok = health.data?.status === 'ok'
  const allowed = (item: Item) => item[3] === 'tokens' ? user.can_manage_tokens : !item[3] || isAdmin
  const all = groups.flatMap(g => g[1]).filter(allowed)
  const item = all.find(i => i[0] === path.split('?')[0])
  const page = item?.[0] || ''
  const title = item?.[1] || '无法访问'
  const group = groups.find(g => g[1].some(i => i[0] === page))?.[0]
  const canAuto = ['overview','progress','submissions','workers','runtime','traffic'].includes(page)
  useEffect(() => {
    document.title = title + ' · Goldbach 控制台'
    const change = () => {
      const next = route()
      if (next === 'runtime') reloadHealth()
      setPath(next); setDrawer(false); setDialog(null); window.scrollTo(0,0)
    }
    const key = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setDrawer(false)
      if (e.key.toLowerCase() === 'k' && (e.metaKey || e.ctrlKey) && !document.querySelector('dialog[open]')) {
        e.preventDefault(); setDialog('search')
      }
    }
    window.addEventListener('keydown',key)
    window.addEventListener('hashchange',change)
    return () => {window.removeEventListener('keydown',key); window.removeEventListener('hashchange',change)}
  }, [title, reloadHealth])
  useEffect(() => {
    const check = () => {
      if (document.hidden || document.querySelector('dialog[open] [data-onetime-secret]')) return
      void refreshSession()
      if (automatic && canAuto && !document.querySelector('dialog[open]')) refresh()
    }
    const timer = setInterval(check, 60000)
    return () => clearInterval(timer)
  }, [automatic, canAuto, refresh, refreshSession])
  async function update() {
    setBusy(true)
    await refreshSession()
    refresh()
    setTimeout(() => setBusy(false), 600)
  }
  return <div className={'workspace' + (collapse ? ' collapsed' : '') + (drawer ? ' drawer' : '')}>
    {drawer && <button className="shade" aria-label="关闭导航" onClick={()=>setDrawer(false)}/>}
    <aside className="rail">
      <a className="brand-link" href="#overview" title="Goldbach"><Brand/></a>
      <nav>{groups.map(([name, children]) => children.some(allowed) && <section key={name}>
        <h3>{name}</h3>
        {children.filter(allowed).map(([id, label, Icon]) => <a key={id} href={'#'+id} title={label}
          onClick={()=>setDrawer(false)} aria-current={id === page ? 'page' : undefined}>
          <Icon/><span>{label}</span></a>)}
      </section>)}</nav>
      <div className="account">
        <button className="profile ghost" onClick={()=>setDialog('profile')} title="当前身份">
          <b className="avatar">{user.handle[0]?.toUpperCase()}</b><span>{user.display_name || user.handle}<small>{role(user)}</small></span>
        </button>
        <button className="icon ghost" aria-label="退出登录" title="退出登录" onClick={logout}><LogOut/></button>
      </div>
    </aside>
    <main className="content">
      <header className="topbar">
        <div className="crumbs">
          <button className="ghost icon desktop" onClick={()=>setCollapse(!collapse)} aria-label="折叠导航"><PanelLeft/></button>
          <button className="ghost icon hamburger" onClick={()=>setDrawer(true)} aria-label="展开导航"><Menu/></button>
          <span>管理控制台</span><ChevronRight/>{group || '页面'}
        </div>
        <div className="header-tools">
          <button className="search-trigger" onClick={()=>setDialog('search')} aria-label="搜索"><Search/><span>快速查找</span><kbd>Ctrl K</kbd></button>
          <button className="ghost icon" title="使用帮助" aria-label="使用帮助" onClick={()=>setDialog('help')}><CircleHelp/></button>
          <button className="ghost environment" title="查看服务健康状态" onClick={()=>go('runtime')}>
            <i className={ok ? 'dot online' : health.loading ? 'dot' : 'dot offline'}/>
            {envName[user.environment] || user.environment}</button>
        </div>
      </header>
      <div className="page">
        <div className="page-title"><h1>{title}</h1>
          <div className="actions">{canAuto && <label className="auto"><input type="checkbox" checked={automatic} onChange={e=>setAutomatic(e.target.checked)}/>每分钟刷新</label>}
            <button onClick={update} disabled={busy} aria-label="刷新数据"><RefreshCw className={busy ? 'spin' : ''}/><span>刷新</span></button></div>
        </div>
        <CurrentPage key={[path,user.scopes.join(','),user.can_manage_tokens].join(':')} page={page} health={health}/>
      </div>
    </main>
    {dialog === 'search' && <Palette items={all} close={()=>setDialog(null)}/>}
    {dialog === 'profile' && <Modal title="当前身份" onClose={()=>setDialog(null)}>
      <Fields items={[['账号',user.handle], ['角色',role(user)], ['环境',user.environment], ['令牌 ID',user.token_id]]}/>
      <div className="actions">{user.scopes.map(s=><Badge key={s} tone="purple">{s}</Badge>)}</div>
      <div className="modal-actions"><button onClick={logout}><LogOut/>退出登录</button></div>
    </Modal>}
    {dialog === 'help' && <Modal title="使用帮助" onClose={()=>setDialog(null)}><div className="stack help">
      <p>按 Ctrl / ⌘ + K 可查找功能和任务。除标明 UTC 的统计日期外，时间按北京时间显示。刷新按钮同步当前页面数据与权限，浏览器重新加载会退出登录。</p>
      <p>发布者可以维护研究内容、审核难题，查看公开提交。管理员还可管理任务可见性、审批路线、查看审计记录与非公开提交。已有超级管理员时，仅超级管理员可管理令牌。</p>
      <p>请在运行监控中核对当前环境与发布版本。维护、恢复、封禁和人工补分需按站点运维手册在受控环境执行。</p>
      <a href="/" target="_blank" rel="noreferrer">研究平台 <ArrowUpRight/></a>
      <a href="https://github.com/Goldbach-Proofs/goldbach-web" target="_blank" rel="noreferrer">项目仓库 <ArrowUpRight/></a>
    </div></Modal>}
  </div>
}

function App() {
  const [user, setUser] = useState<Session | null>(null)
  const [reason, setReason] = useState('')
  const [toast, setToast] = useState('')
  const [revision, setRevision] = useState(0)
  const active = useRef<ReturnType<typeof client> | null>(null)
  const end = useCallback((message = '') => {
    active.current = null
    setUser(null); setToast(''); setReason(message)
    history.replaceState(null,'',location.pathname)
  }, [])
  useEffect(() => {
    const clear = () => end()
    window.addEventListener('pagehide',clear)
    return () => window.removeEventListener('pagehide',clear)
  }, [end])
  useEffect(() => {
    if (!toast) return
    const timer = setTimeout(() => setToast(''), 4000)
    return () => clearTimeout(timer)
  }, [toast])
  const refreshSession = useCallback(async () => {
    const current = active.current
    if (!current) return
    try {
      const next = await current<Session>(sessionPath)
      if (active.current === current) setUser(next)
    } catch (e) {
      if (active.current === current) setToast((e as Error).message)
    }
  }, [])
  const workspace = useMemo(() => user && active.current ? {
    user, isAdmin: user.is_admin, canPublish: user.is_admin || user.scopes.includes('publish'),
    request: active.current, revision, refreshSession, refresh: () => setRevision(x => x + 1),
    go: (page:string) => {location.hash = page}, notify: setToast,
  } : null, [revision,user,refreshSession])
  if (!workspace) return <Login reason={reason} enter={(token,actor)=>{
    const api = client(token, message => {if (active.current === api) end(message)})
    active.current = api
    setUser(actor)
  }}/>
  return <ConsoleContext.Provider value={workspace}><Shell logout={()=>end()}/>
    {toast && <div className="toast" role="status"><CheckCircle2/>{toast}<button className="ghost icon" aria-label="关闭提示" onClick={()=>setToast('')}><X/></button></div>}
  </ConsoleContext.Provider>
}

// Staging adds version details after load. The banner can then wrap onto
// additional lines, including while the mobile navigation is open.
const root = document.getElementById('root')!
const banner = document.querySelector<HTMLElement>('body > aside[role=status]')
if (banner) {
  const syncHeight = () => root.style.setProperty('--banner', banner.offsetHeight + 'px')
  syncHeight()
  new ResizeObserver(syncHeight).observe(banner, { box: 'border-box' })
}
createRoot(root).render(<App/>)
