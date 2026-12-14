import { useState, type FormEvent } from 'react'
import { ArrowRight, ArrowUpRight, Eye, EyeOff, KeyRound, LoaderCircle, LockKeyhole } from 'lucide-react'
import { ApiError, client, sessionPath, type Session } from './api'

export function Brand() {
  return <div className="brand">
    <img className="brand-mark" src="/goldbach-icon.svg?v=a2278965" alt="" />Goldbach</div>
}

// A parametric, twisted torus. Draw the two families of curves separately
// to keep the surface continuous at every size without a raster background.
function Manifold() {
  function point(u: number, v: number) {
    const r = 157 + (56 + 21 * Math.cos(3 * u)) * Math.cos(v)
    const x = r * Math.cos(u)
    const y = r * Math.sin(u)
    const z = 58 * Math.sin(v) + 76 * Math.sin(3 * u + .4)
    const a = y * .65 - z * .76
    return [(300 + x * .925 + a * .38).toFixed(1), (267 - x * .38 + a * .925).toFixed(1)].join(',')
  }
  const curve = (i: number, vertical: boolean) => Array.from({ length: 181 }, (_, j) => {
    const t = Math.PI * j / 90
    return vertical ? point(i * Math.PI / 57, t) : point(t, i * Math.PI / 20 + t * 2)
  }).join(' ')
  return <svg className="manifold" viewBox="0 0 600 540" fill="none" aria-hidden="true">
    <defs>
      <linearGradient id="wire" x1="0" x2="1" y1="1" y2=".1">
        <stop stopColor="#4d6cff"/><stop offset=".35" stopColor="#aab3ff"/>
        <stop offset=".66" stopColor="#e2deff"/><stop offset="1" stopColor="#77e1ff"/>
      </linearGradient>
      <radialGradient id="glow"><stop stopColor="#7974ff" stopOpacity=".55"/><stop offset="1" stopColor="#5c49ef" stopOpacity="0"/></radialGradient>
    </defs>
    <circle cx="300" cy="265" r="264" fill="url(#glow)"/>
    <g stroke="#c3ceff" strokeWidth=".8" opacity=".29">
      <circle cx="300" cy="265" r="244" strokeDasharray="2 7"/>
      <path d="M300 0V540M12 265H588" strokeDasharray="4 7"/>
      <circle cx="300" cy="265" r="202"/>
    </g>
    <g stroke="url(#wire)" strokeWidth=".85">
      {Array.from({length:114}, (_, i) => <polyline key={i} points={curve(i,true)} opacity=".34"/>)}
      {Array.from({length:40}, (_, i) => <polyline key={'u'+i} points={curve(i,false)} opacity={i % 5 ? '.66' : '1'}/>)}
    </g>
    {[[56,265],[300,21],[544,265],[300,509],[102,122],[473,437]].map(([x,y]) =>
      <g key={x+'-'+y} transform={'translate('+x+','+y+')'} fill="#dae1ff"><circle r="3"/><circle r="8" opacity=".18"/></g>)}
  </svg>
}

function LoginForm({reason, enter}: {reason: string; enter: (token: string, actor: Session) => void}) {
  const [error, setError] = useState(reason)
  const [visible, setVisible] = useState(false)
  const [busy, setBusy] = useState(false)
  async function login(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    const token = (event.currentTarget.elements.namedItem('access') as HTMLInputElement).value.trim()
    if (!/^[!-~]+$/.test(token)) return setError('请输入有效的访问令牌。')
    setBusy(true)
    setError('')
    try {
      const actor = await client(token, () => {} )<Session>(sessionPath)
      enter(token, actor)
    } catch (e) {
      setError(e instanceof ApiError && e.code === 'forbidden'
        ? '此令牌没有管理权限，请使用发布者或管理员令牌。' : (e as Error).message)
      setBusy(false)
    }
  }
  return <form className="sign-in" onSubmit={login} autoComplete="off">
    <h1>登录管理控制台</h1>
    <p>使用 Goldbach 访问令牌登录，系统将自动识别权限。</p>
    <label htmlFor="access">访问令牌 <span>Token</span></label>
    <div className={'secret-input' + (error ? ' invalid' : '')}>
      <KeyRound/>
      <input id="access" autoComplete="off" type={visible ? 'text' : 'password'} placeholder="请输入 Token"
        spellCheck={false} required maxLength={512} autoFocus onInput={() => setError('')} aria-invalid={!!error} />
      <button className="icon ghost" type="button" aria-label={visible ? '隐藏令牌' : '显示令牌'} onClick={() => setVisible(!visible)}>
        {visible ? <EyeOff/> : <Eye/>}
      </button>
    </div>
    {error && <p className="error" role="alert">{error}</p>}
    <button disabled={busy} className="primary login-submit">{busy ? <>正在验证<LoaderCircle className="spin"/></> : <>进入控制台<ArrowRight/></>}</button>
    <div className="login-help"><LockKeyhole/>令牌仅保存在本页内存中，刷新或关闭页面后清除。</div>
    <details><summary>如何获取访问令牌？</summary>
      请联系项目管理员签发带有 publish、admin 或 super_admin 权限的控制平面令牌。普通提交令牌无法登录。
    </details>
  </form>
}

export default function Login(props: Parameters<typeof LoginForm>[0]) {
  return <div className="entrance">
    <section className="art">
      <Brand/>
      <Manifold/>
      <div className="art-caption"><span>GOLDBACH PROOFS</span><div>形式化数学研究平台</div></div>
    </section>
    <section className="login-area">
      <a className="back" href="/">返回主站 <ArrowUpRight/></a>
      <LoginForm {...props}/>
    </section>
  </div>
}
