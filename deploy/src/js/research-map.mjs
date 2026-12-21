/*
 * 【模块职责】交互式黑板研究地图组件（research-map.mjs）
 * 【设计意图】把原内联自执行 IIFE 改造为标准 ES Module 工厂函数 `createResearchMap()`，显式声明全部外部依赖
 *            （`api` / `config` / `dom` / `evidence` / `motion` / `state` / `tasks`），消除所有旧闭包隐式全局引用，
 *            既支持浏览器单包执行也支持原生 Node ESM 单元测试。
 * 【核心实现】导出 `createResearchMap()`，负责路线层级 DAG 渲染、横竖排切换、依赖链高亮、路线子视图搜索与 SVG 连线绘制。
 */

import { loadDisclosure, loadTaskDetail, loadTaskPage } from './api.mjs';
import { PAGE_SIZE, lang, locale, repository, strings, topic } from './config.mjs';
import { closedClaimLabel, element, reportLabel, routeDescription, runLink, taskHref } from './dom.mjs';
import { cutEvidence, taskClaimMetrics } from './evidence.mjs';
import { plainTextOf, renderMathIn } from './latex.mjs';
import { motionOK, settle } from './motion.mjs';
import { appState, dom } from './state.mjs';
import { assigned, challengeOnlySummary, chooseProgram, hardFlagSummary, openGap, programName, rememberTasks, setPage } from './tasks.mjs';

export function createResearchMap() {
const root=document.getElementById('research-map-v4');
let tracks=[],T=new Map(),G=new Map(),groups=new Map(),upstream=new Map(),initialized=false;
let routeMetrics = {}, totalTasks = 0, trackData = null, trackPage = 1, trackRequest = 0;
let trackSearchTimer, globalSearchTimer, globalSearchRequest = 0;
function metrics(id, programName = null) {
  const grouped = routeMetrics[id] || {};
  const result = { total: 0, open: 0, open_target: 0, verified: 0, available: 0, target: 0, progress: 0 };
  for (const row of programName ? [grouped[programName] || {}] : Object.values(grouped)) {
    for (const [key, value] of Object.entries(row)) result[key] = (result[key] || 0) + value;
  }
  result.pct = result.total ? 100 * result.verified / result.total : 0;
  return result;
}
const endpointId='L-goldbach-binary-pointwise-positivity';
const tr=(zh,en)=>lang==='zh'?zh:en;
const goalTitle=()=>topic?plainTextOf(document.getElementById('page-title')).trim():tr('强哥德巴赫猜想','Strong Goldbach conjecture');
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const palette={foundation:'#a0c6a1',grh:'#9ab9d7',correlation:'#ebc883',exceptions:'#c4acd7'},roleName=lang==='zh'?{target:'待突破',conditional:'条件归约',lemma:'支撑引理',endpoint:'终点'}:{target:'Open target',conditional:'Conditional',lemma:'Supporting lemma',endpoint:'Target'},distance=new Map();
function dist(id,seen=new Set()){if(distance.has(id))return distance.get(id);if(seen.has(id))throw Error('路线存在循环依赖');let next=new Set(seen);next.add(id);let out=T.get(id).feeds||[],d=out.length?1+Math.max(...out.map(x=>dist(x,next))):0;distance.set(id,d);return d}
function closure(id,next){let set=new Set(),stack=[id];while(stack.length){let x=stack.pop();if(set.has(x))continue;set.add(x);for(const v of next(x))stack.push(v)}return set}
let boardRevealed=false,pendingChalk=false,enterTimer=0,expandTimer=0;
let focus=null,hover=null,onlyChain=false,compact=true,horizontal=false,directionChosen=false,field=null,globalFilter='all',savedScrollY=0,currentTrack=null,observer=null,pendingGap=null,expanded=null,localFilter='all',localSearch='',indexMode=false;
const directionKey='goldbach-map-direction',wideDirection=()=>window.innerWidth>=2400;try{const saved=localStorage.getItem(directionKey);if(saved==='horizontal'||saved==='vertical'){horizontal=saved==='horizontal';directionChosen=true}}catch{}if(!directionChosen)horizontal=wideDirection();function syncDirection(){root?.querySelectorAll('[data-direction]').forEach(x=>x.classList.toggle('active',(x.dataset.direction==='horizontal')===horizontal))}syncDirection();
function status(g){if(g.refutation)return g.refutation.status==='verified'?'refuted':'progress';if(g.proved||g.resolved)return 'verified';if(g.claims_closed)return 'closed';if(assigned(g))return 'progress';return g.role==='target'?'target':'available'}
function statusText(g){if(status(g)==='closed')return closedClaimLabel(g);if(g.refutation){const v=g.refutation.status==='verified';return lang==='zh'?(v?'已证伪':'反证待核验'):(v?'Refuted':'Refutation under review')}if(g.resolved&&!g.proved)return tr('已解决','Resolved');return ({verified:lang==='zh'?'已核查':'Verified',progress:lang==='zh'?'处理中':'In progress',target:lang==='zh'?'待突破':'Open target',available:lang==='zh'?'可领取':'Available'})[status(g)]}
function trackSets(id){return {up:closure(id,x=>upstream.get(x)||[]),down:closure(id,x=>T.get(x)?.feeds||[])}}
function scrollRestore(){requestAnimationFrame(()=>{window.scrollTo({top:savedScrollY,behavior:'instant'});requestAnimationFrame(drawBoard)})}
function enterTrack(id,gap){if(!groups.has(id))return;if(!currentTrack)savedScrollY=window.scrollY;pendingGap=gap||null;if(location.hash===`#route=${encodeURIComponent(id)}`){renderRoute();return}location.hash=`route=${encodeURIComponent(id)}`}
function goOverview(){if(currentTrack)location.hash='';else renderRoute()}
function renderRoute(){let wasTrack=currentTrack;let m=location.hash.match(/^#route=(.+)$/),id=m?decodeURIComponent(m[1]):null;if(id&&!groups.has(id))id=null;currentTrack=id;observer?.disconnect();root.classList.add('rm-entering');clearTimeout(enterTimer);enterTimer=setTimeout(()=>root.classList.remove('rm-entering'),1200);if(id){localFilter='all';localSearch='';indexMode=false;expanded=pendingGap;pendingGap=null;trackPage=1;trackData=null;root.querySelector('#map-overview').hidden=true;root.querySelector('#map-route-view').hidden=false;root.querySelector('#map-route-view').replaceChildren(element('p', tr('正在加载路线…','Loading route…')));root.querySelector('#map-focusbar').hidden=true;refreshTrack({focus: expanded});root.scrollIntoView({block:'start',behavior:'instant'});if(expanded)requestAnimationFrame(()=>root.querySelector(`[data-item="${CSS.escape(expanded)}"]`)?.scrollIntoView({block:'center'}));}else{root.querySelector('#map-overview').hidden=false;root.querySelector('#map-route-view').hidden=true;root.querySelector('#map-route-view').innerHTML='';renderBoard();renderFocus();if(wasTrack)scrollRestore()}}
function renderBoard(){let html='';let active=focus||hover,sets=active?trackSets(active):null,board=root.querySelector('#rm-board'),isHorizontal=horizontal&&window.innerWidth>640;board.classList.toggle('horizontal',isHorizontal);board.classList.toggle('chain-horizontal',isHorizontal&&onlyChain&&!!focus);for(let d=0;d<=Math.max(...distance.values());d++){let list=tracks.filter(t=>dist(t.id)===d).filter(t=>!onlyChain||!focus||sets.up.has(t.id)||sets.down.has(t.id)).filter(t=>metrics(t.id, field)[globalFilter==='all'?'total':globalFilter==='target'?'open_target':'open'] > 0).sort((a,b)=>Number(b.id.startsWith('frontier-'))-Number(a.id.startsWith('frontier-'))||a.title[lang].localeCompare(b.title[lang],locale));if(!list.length)continue;html+=`<section class="level" data-depth="${d}"><h3>${lang==='zh'?'第 '+(d+1)+' 层':'Layer '+(d+1)} · ${d===0?tr('无已登记的下游路线','No listed downstream routes'):`${tr('研究链长度','Research chain length')} ${d}`}</h3><div class="grid count-${Math.min(list.length,4)}">`;for(const t of list){let c=metrics(t.id, field),n=c.open_target,muted=active&&!sets.up.has(t.id)&&!sets.down.has(t.id);html+=`<div class="track ${compact?'compact':'full'} ${focus===t.id?'selected':''} ${muted?'dim':''}" data-track="${esc(t.id)}" style="--c:${palette[Object.keys(routeMetrics[t.id] || {}).sort((a,b)=>metrics(t.id,b).total-metrics(t.id,a).total)[0]] || palette.foundation}" tabindex="0" role="button" aria-label="${tr('聚焦','Focus')} ${esc(t.title[lang])}" title="${esc(t.description[lang])}"><div class="track-title"><strong>${esc(t.title[lang])}</strong>${n?`<span class="target-badge">${lang==='zh'?`${n} 待突破`:`${n} open target${n===1?'':'s'}`}</span>`:''}</div>${compact?'':`<span class="description">${esc(t.description[lang])}</span>`}<span class="stats">${tr('已核查 / 全部','Verified / Total')}：${c.verified} / ${c.total}</span><span class="bar"><i style="width:${c.pct}%"></i></span><button class="enter-small" data-enter="${esc(t.id)}">${tr('查看','View')} ${c.total} ${tr('条引理','lemmas')} →</button></div>`}html+='</div></section>'}root.querySelector('#rm-levels').innerHTML=html;renderMathIn(root.querySelector('#rm-levels'),{inlineOnly:true});if(!boardRevealed&&motionOK()&&'IntersectionObserver' in window){boardRevealed=true;board.classList.add('rm-pending');let reveal=new IntersectionObserver(es=>{if(es.some(e=>e.isIntersecting)){board.classList.remove('rm-pending');reveal.disconnect()}},{threshold:.12});reveal.observe(board)}requestAnimationFrame(drawBoard)}
function drawBoard(){if(currentTrack)return;let board=root.querySelector('#rm-board'),svg=root.querySelector('#rm-board-svg');if(!board||!svg)return;let rect=board.getBoundingClientRect();svg.setAttribute('viewBox',`0 0 ${rect.width} ${rect.height}`);let isHorizontal=board.classList.contains('horizontal'),center=el=>{let r=el.getBoundingClientRect();return{x:r.left-rect.left+r.width/2,y:r.top-rect.top+r.height/2,left:r.left-rect.left,right:r.right-rect.left,top:r.top-rect.top,bottom:r.bottom-rect.top}},nodes=new Map([...board.querySelectorAll('[data-track]')].map(x=>[x.dataset.track,center(x)])),paths='';function edge(a,b,gold,op,from,to){let d;if(isHorizontal){let x1=a.right,x2=b.left-2,span=Math.max(0,x2-x1),lead=Math.min(12,Math.max(6,span*.22)),ex=x2-lead,dx=Math.max(8,(ex-x1)*.5);d=`M ${x1} ${a.y} C ${x1+dx} ${a.y}, ${ex-dx} ${b.y}, ${ex} ${b.y} L ${x2} ${b.y}`}else{let y1=a.top,y2=b.bottom+2,span=Math.max(0,y1-y2),lead=Math.min(12,Math.max(6,span*.22)),ey=y2+lead,dy=Math.max(10,(y1-ey)*.5);d=`M ${a.x} ${y1} C ${a.x} ${y1-dy}, ${b.x} ${ey+dy}, ${b.x} ${ey} L ${b.x} ${y2}`}paths+=`<path data-from="${esc(from)}" data-to="${esc(to)}" d="${d}"/>`}
for (const track of tracks) {
  if (!nodes.has(track.id)) continue;
  for (const downstream of track.feeds || []) {
    if (nodes.has(downstream)) edge(nodes.get(track.id), nodes.get(downstream), 0, 0, track.id, downstream);
  }
}
svg.innerHTML=`<defs><marker id="arr-gold" viewBox="0 0 8 8" refX="8" refY="4" markerWidth="5.5" markerHeight="5.5" orient="auto"><path d="M0 0L8 4L0 8Z" fill="#e3c580"/></marker><marker id="arr-mint" viewBox="0 0 8 8" refX="8" refY="4" markerWidth="5.5" markerHeight="5.5" orient="auto"><path d="M0 0L8 4L0 8Z" fill="#a0c6a1"/></marker></defs>${paths}`;paintBoard()}
function paintBoard(){let board=root.querySelector('#rm-board'),svg=root.querySelector('#rm-board-svg');if(!board||!svg||currentTrack)return;let active=focus||hover,sets=active?trackSets(active):null;svg.classList.toggle('has-active',!!active);for(const p of svg.querySelectorAll('path[data-from]')){let a=p.dataset.from,b=p.dataset.to,down=!!active&&sets.down.has(a)&&sets.down.has(b),up=!!active&&sets.up.has(a)&&sets.up.has(b);p.classList.toggle('on',down||up);p.classList.toggle('on-down',down)}for(const el of board.querySelectorAll('[data-track]')){el.classList.toggle('selected',focus===el.dataset.track);el.classList.toggle('dim',!!active&&!sets.up.has(el.dataset.track)&&!sets.down.has(el.dataset.track))}if(pendingChalk){pendingChalk=false;if(motionOK())for(const p of svg.querySelectorAll('path.on')){let len=p.getTotalLength();if(len)p.animate([{strokeDasharray:`${len} ${len}`,strokeDashoffset:len},{strokeDasharray:`${len} ${len}`,strokeDashoffset:0}],{duration:600,easing:'cubic-bezier(.3,0,.1,1)'})}}}
function setFocus(id){let rebuild=onlyChain;focus=id;hover=null;pendingChalk=!!id;if(!id)onlyChain=false;if(rebuild)renderBoard();else paintBoard();renderFocus()}
function renderFocus(){let bar=root.querySelector('#map-focusbar'),wasHidden=bar.hidden;bar.hidden=!focus||!!currentTrack;if(bar.hidden)return;if(wasHidden)settle(bar,0,200,{opacity:0,transform:`translateY(${window.innerWidth<=640?8:-8}px)`});let t=T.get(focus),up=upstream.get(focus)||[],down=t.feeds||[],buttons=a=>a.map(x=>`<button class="flow-focus" data-focus="${esc(x)}">${esc(T.get(x).title[lang])}</button>`).join('、'),summarize=a=>a.length>3?`${buttons(a.slice(0,3))} ${lang==='zh'?'等 '+a.length+' 条':'and '+a.length+' total'}`:buttons(a);bar.innerHTML=`<div class="focus-inner"><div class="focus-copy"><div class="flowline">${up.length?`${summarize(up)} → `:''}<b>${lang==='zh'?`【当前：${esc(t.title[lang])}】`:`Current: ${esc(t.title[lang])}`}</b>${down.length?` → ${summarize(down)}`:''}</div></div><div class="focus-actions"><button id="chain-toggle" aria-pressed="${onlyChain}">${onlyChain?tr('显示全部路线','Show all routes'):tr('仅看相关链路','Related routes only')}</button><button data-enter="${esc(focus)}" class="primary">${tr('查看','View')} ${metrics(focus).total} ${tr('条引理','lemmas')} →</button><button id="clear-focus">${tr('取消聚焦','Clear focus')}</button></div></div>`;renderMathIn(bar,{inlineOnly:true})}
function gapGraph(id){let all=groups.get(id),set=new Set(all.map(g=>g.id)),parents=new Map(all.map(g=>[g.id,[]])),depths=new Map();for(const g of all)for(const d of g.depends_on||[])if(set.has(d))parents.get(d).push(g.id);function depth(g,seen=new Set()){if(depths.has(g.id))return depths.get(g.id);if(seen.has(g.id))return 0;let ns=new Set(seen);ns.add(g.id);let ds=(g.depends_on||[]).filter(x=>set.has(x)).map(x=>depth(G.get(x),ns));let n=ds.length?1+Math.max(...ds):0;depths.set(g.id,n);return n}all.forEach(g=>depth(g));return {set,parents,depths,hasEdges:all.some(g=>(g.depends_on||[]).some(x=>set.has(x)))}}
function gapRelated(id,graph){if(!id)return new Set();let a=closure(id,x=>(G.get(x)?.depends_on||[]).filter(d=>graph.set.has(d))),b=closure(id,x=>graph.parents.get(x)||[]);return new Set([...a,...b])}
function ordered(id,graph){let rank=g=>g.role==='target'?2:g.role==='conditional'?1:0;return [...groups.get(id)].sort((a,b)=>rank(b)-rank(a)||graph.depths.get(b.id)-graph.depths.get(a.id)||a.id.localeCompare(b.id,undefined,{numeric:true}))}
function details(g) {
  return '<div class="detail-inline" data-task-detail>' +
    '<code>' + esc(g.id) + '</code></div>';
}

function rowBadgesHtml(g){const parts=[],ch=challengeOnlySummary(g),hf=hardFlagSummary(g);if(ch)parts.push(`<span class="challenge-only-chip" title="${esc(ch.title)}">${esc(ch.badge)}</span>`);if(hf){parts.push(`<span class="hard-flag-chip" title="${esc(hf.title)}">${esc(hf.badge)}</span>`);if(hf.pendingBadge)parts.push(`<span class="hard-flag-pending">${esc(hf.pendingBadge)}</span>`)}return parts.length?`<span class="row-badges">${parts.join('')}</span>`:''}
function refutationBadgeHtml(g){if(!g.refutation)return '';const pr=Number(g.refutation.pr),head=typeof g.refutation.head==='string'&&/^[a-f0-9]{40}$/.test(g.refutation.head)?g.refutation.head:'';if(pr>0)return ` <a href="${repository}/pull/${pr}">${statusText(g)} · PR #${pr}</a>`;if(head)return ` <a href="${repository}/commit/${head}">${statusText(g)} · ${head.slice(0,8)}</a>`;return ''}
function resolvedDetails(g){const curProb=topic||'goldbach',nodes=g.dependency_nodes||{},parents=g.dependents||[],renderRef=id=>{const n=nodes[id],mark=n?.refuted?'✗ ':((n?.proved||n?.resolved)?'✓ ':'');if(n?.problem&&n.problem!==curProb)return `<a href="${esc(taskHref(id,n.problem))}">${mark}${esc(id)} [${esc(n.problem)}]</a>`;return `<button data-gap-jump="${esc(id)}">${mark}${esc(id)}</button>`},links=ids=>ids.length?ids.map(renderRef).join(' · '):tr('无','None'),statementBlock=g.answer_review&&g.question?`<div class="detail-statement detail-question">${esc(g.question)}</div>`:`<pre>${esc(g.statement||tr('未提供','Not provided'))}</pre>`;return `<div class="detail-inline"><div class="detail-title"><b>${esc(g.id)}</b><span class="state ${status(g)}">● ${statusText(g)} ${esc(reportLabel(g))}</span><span class="role">${esc(roleName[g.role]||tr('命题','Statement'))}</span>${rowBadgesHtml(g)}<button type="button" class="open-detail-btn" data-open-gap="${esc(g.id)}">${tr('打开详情弹窗 ↗','Open detail modal ↗')}</button></div><p>${esc(g.plain_statement?.[lang]||tr('无中文说明','No statement available'))}</p>${g.brief?.[lang]?`<p class="muted">${esc(g.brief[lang])}</p>`:''}${taskClaimMetrics(g).outerHTML}<div class="related"><b>${tr('上游依赖：','Prerequisites: ')}</b>${links(g.depends_on||[])}<br><b>${tr('下游影响：','Supports: ')}</b>${links(parents)}</div><p class="muted">${tr('文件路径：','File: ')}${esc(g.file||tr('未指定','Not specified'))}</p><b>${tr('Lean 表述','Lean statement')}</b>${g.latest?runLink(g.latest,strings.latestRun).outerHTML:''}${refutationBadgeHtml(g)}${g.source && /^https?:\/\//i.test(g.source)?` <a href="${esc(g.source)}" rel="noopener noreferrer">${tr('阅读来源 ↗','Read source ↗')}</a>`:''}${statementBlock}${cutEvidence(g).outerHTML}</div>`}
async function refreshTrack({ focus: task = null, preserve = false } = {}) {
  if (!currentTrack) return;
  const route = currentTrack;
  const request = ++trackRequest;
  const hadData = Boolean(trackData);
  try {
    const data = await loadTaskPage({
      route, page: trackPage, state: localFilter, q: localSearch.trim().slice(0, 500),
      ...(task ? { focus: task } : {}),
    });
    if (request !== trackRequest || route !== currentTrack) return;
    rememberTasks(data.gaps);
    trackData = data;
    trackPage = data.page;
    groups.set(route, data.gaps);
    G = new Map(data.gaps.map(gap => [gap.id, gap]));
    renderTrack();
    if (task && !preserve) root.querySelector(`[data-item="${CSS.escape(task)}"]`)?.scrollIntoView({block:'center'});
  } catch {
    if (request !== trackRequest || route !== currentTrack) return;
    if (hadData) return;
    trackData = null;
    const back = element('button', tr('返回研究地图', 'Back to research map'));
    back.id = 'back-overview';
    const retry = element('button', tr('重试', 'Retry'));
    retry.onclick = () => refreshTrack({focus: task});
    root.querySelector('#map-route-view').replaceChildren(back, element('p', strings.failure), retry);
  }
}

function renderTrack(){
  if (!currentTrack || !trackData) return;
  const active = root.querySelector('#track-search');
  const focused = !!active && active === document.activeElement;
  const caret = focused ? active.selectionStart : null;
  observer?.disconnect();
  const id = currentTrack, t = T.get(id), ct = metrics(id), graph = gapGraph(id);
  graph.hasEdges ||= trackData.has_edges;
  const shown = trackData.gaps, all = {length: ct.total};
  const toButton = x => `<button data-nav="${esc(x)}">${esc(T.get(x).title[lang])}</button>`;
  const feed = t?.feeds || [], ups = upstream.get(id) || [];
  const description = t?.description[lang] || (id === '__goal'
    ? tr('查看主命题的正式表述。', 'Read the formal statement.')
    : tr('支撑研究地图的早期核心命题。', 'Early statements supporting the research map.'));
  const downstream = feed.length
    ? `<span>${tr('研究成果可供', 'Research supports')}</span>${feed.map(toButton).join(' ')}`
    : t ? `<span>${tr('无已登记的下游路线', 'No listed downstream routes')}</span>` : '';
let toolbar=[['all',`${tr('全部','All')} ${all.length}`],['open',tr('仅未通过','Not verified')],['target',tr('仅待突破','Open targets')],...(graph.hasEdges?[['chain',tr('仅依赖链','Dependency chain')]]:[])].map(([k,v])=>`<button data-filter="${k}" class="${localFilter===k?'active':''}">${v}</button>`).join('');
let rows=shown.map(g=>`<div class="item status-${status(g)}" data-item="${esc(g.id)}"><div class="row ${expanded===g.id?'active':''}" data-row="${esc(g.id)}" role="button" tabindex="0" aria-expanded="${expanded===g.id}"><span class="lemma-id" title="${esc(g.id)}">${esc(g.id.replace(/^L-goldbach-/,''))}</span><span class="state ${status(g)}">● ${statusText(g)} ${esc(reportLabel(g))}</span><span class="role">${esc(roleName[g.role]||tr('命题','Statement'))}</span><span class="statement">${rowBadgesHtml(g)}${esc(g.plain_statement?.[lang]||g.brief?.[lang]||tr('无中文说明','No statement available'))}</span><span class="expand">${expanded===g.id?tr('收起 ▴','Collapse ▴'):tr('展开 ▾','Expand ▾')}</span></div>${expanded===g.id?details(g):''}</div>`).join('');
let chips=shown.map(g=>`<button data-index="${esc(g.id)}" class="index-chip ${status(g)} ${expanded===g.id?'selected':''}" title="${esc(g.id)}"><span>●</span> ${esc(g.id.replace(/^L-goldbach-/,''))}</button>`).join('');
root.querySelector('#map-route-view').innerHTML=`<div class="backbar"><button id="back-overview">← ${tr('返回研究地图','Back to research map')}</button><span class="breadcrumb">${esc(goalTitle())} / ${t?`${lang==='zh'?'第 '+(dist(id)+1)+' 层':'Layer '+(dist(id)+1)} / ${esc(t.title[lang])}`:(id==='__goal'?tr('主命题','Main statement'):tr('核心主干引理','Core lemmas'))}</span></div><div class="track-header"><div class="header-info"><h1>${esc(t?.title[lang]||(id==='__goal'?tr('强哥德巴赫猜想','Strong Goldbach conjecture'):tr('核心主干引理','Core lemmas')))} <small>（${all.length} ${tr('条','lemmas')}）</small></h1>${routeDescription(description)}<div class="track-flows">${ups.length?`<span>${tr('上游路线：','Upstream: ')}</span>${ups.map(toButton).join(' ')}`:''}${downstream}</div></div><div class="header-progress"><span>${tr('已核查 / 全部','Verified / Total')}</span><b>${ct.verified} / ${all.length}</b><div class="bar"><i style="width:${ct.pct}%"></i></div><div class="legend"><span class="verified">● ${tr('已核查','Verified')} ${ct.verified}</span><span class="target">● ${tr('待突破','Open targets')} ${ct.target}</span><span class="available">● ${tr('未通过','Not verified')} ${ct.progress+ct.available}</span></div></div></div><section class="track-content"><div class="toolbar">${toolbar}<input id="track-search" type="search" placeholder="${tr('路线内搜索编号或中文命题','Search ID or statement')}" value="${esc(localSearch)}"><div class="segments"><button data-view="list" class="${!indexMode?'active':''}">${tr('列表','List')}</button><button data-view="index" ${graph.hasEdges?`disabled title="${tr('该路线包含依赖关系','This route has dependencies')}"`:''} class="${indexMode?'active':''}">${tr('紧凑索引','Compact index')}</button></div></div><div class="countline">${tr('共','Total')} ${all.length} · ${tr('当前显示','shown')} ${shown.length} · ${trackPage}/${Math.max(1, Math.ceil(trackData.total/PAGE_SIZE))}</div><div class="segments"><button data-track-page="${trackPage-1}" ${trackPage<=1?'disabled':''}>${tr('上一页','Previous')}</button><button data-track-page="${trackPage+1}" ${trackPage*PAGE_SIZE>=trackData.total?'disabled':''}>${tr('下一页','Next')}</button></div>${shown.length?(indexMode&&!graph.hasEdges?`<div class="index-area">${expanded&&shown.some(g=>g.id===expanded)?`<div class="index-detail" data-item="${esc(expanded)}">${details(G.get(expanded))}</div>`:''}<div class="index-grid">${chips}</div></div>`:`<div class="proof ${graph.hasEdges?'has-rail':''}">${graph.hasEdges?`<div class="rail"><svg aria-label="${tr('路线内真实依赖关系','Dependencies within this route')}"></svg></div>`:''}<div class="listing"><div class="table-head"><span>${tr('引理编号','Lemma ID')}</span><span>${tr('状态','Status')}</span><span>${tr('角色','Role')}</span><span>${tr('引理陈述','Statement')}</span><span>${tr('操作','Action')}</span></div><div class="items">${rows}</div></div></div>`):`<p class="empty">${tr('没有匹配的命题；请选择全部或清除搜索。','No matches; clear the search or filters.')}</p>`}</section>`;
if (focused) {
  const input = root.querySelector('#track-search');
  input.focus({preventScroll:true});
  if (caret !== null) input.setSelectionRange(caret, caret);
}
renderMathIn(root.querySelector('.backbar'), { inlineOnly: true });
renderMathIn(root.querySelector('.track-header'));
renderMathIn(root.querySelector('.track-content'), { inlineOnly: true });
const detailTarget = root.querySelector('[data-task-detail]');
if (detailTarget) {
  const summary = G.get(expanded);
  loadDisclosure(detailTarget, () => loadTaskDetail(summary.id), detail => {
    const parent = detailTarget.parentElement;
    detailTarget.outerHTML = resolvedDetails({ ...summary, ...detail });
    const inlineDetail = parent?.querySelector('.detail-inline');
    if (inlineDetail) renderMathIn(inlineDetail);
  });
}
if(graph.hasEdges&&shown.length&&!indexMode){let container=root.querySelector('.items');observer=new ResizeObserver(()=>drawRail(id));observer.observe(container);for(const item of container.children)observer.observe(item);requestAnimationFrame(()=>drawRail(id))}}
function drawRail(id){if(id!==currentTrack)return;let rail=root.querySelector('.rail'),svg=rail?.querySelector('svg'),container=root.querySelector('.items');if(!svg||!container)return;let graph=gapGraph(id),items=[...container.querySelectorAll('.item')],map=new Map(items.map((it,i)=>{let row=it.querySelector('.row').getBoundingClientRect(),base=rail.getBoundingClientRect();return [it.dataset.item,{y:row.top+row.height/2-base.top,index:i}]})),w=rail.clientWidth,h=container.offsetHeight+(container.getBoundingClientRect().top-rail.getBoundingClientRect().top),orderedAll=ordered(id,graph),assigned=new Map(),xFor=i=>12+(w-28)*i/4;for(const [i,g] of orderedAll.entries()){let ps=graph.parents.get(g.id)||[],parent=ps.find(x=>assigned.has(x)),siblings=parent?(G.get(parent).depends_on||[]).filter(x=>graph.set.has(x)):[],j=siblings.indexOf(g.id);assigned.set(g.id,g.role==='target'||g.role==='endpoint'?4:parent&&j===0?assigned.get(parent):(graph.depths.get(g.id)+Math.max(0,j)+i)%4)}for(const [id,n] of map)n.x=xFor(assigned.get(id));let rel=gapRelated(expanded,graph),paths='';for(const [key,n] of map)for(const dep of G.get(key).depends_on||[])if(map.has(dep)){let a=map.get(dep),b=n,mid=(a.y+b.y)/2,on=rel.has(key)&&rel.has(dep);paths+=`<path data-from="${esc(dep)}" data-to="${esc(key)}" d="M${a.x} ${a.y} L${a.x} ${mid} C${a.x} ${mid-10},${b.x} ${mid+10},${b.x} ${mid} L${b.x} ${b.y}" stroke="${on?'#e3c580':'#a4b9a5'}" stroke-opacity="${expanded&&!on?.2:.75}" stroke-width="${on?2:1}" fill="none"/>`}
for(const [key,n] of map){let target=G.get(key).role==='target';if(key===expanded)paths+=`<path d="M${n.x} ${n.y}H${w}" stroke="#e3c580" stroke-width="1.5"/>`;if(target)paths+=`<circle cx="${n.x}" cy="${n.y}" r="8" fill="#183126" stroke="#e3c580"/><path d="M${n.x} ${n.y-9}v-8 m-3 3 3-3 3 3" fill="none" stroke="#e3c580"/>`;paths+=`<circle data-node="${esc(key)}" cx="${n.x}" cy="${n.y}" r="${target?5:3.5}" fill="${rel.has(key)||target?'#e3c580':'#d8e5d8'}"/>`}rail.style.height=h+'px';svg.style.height=h+'px';svg.setAttribute('viewBox',`0 0 ${w} ${h}`);svg.innerHTML=paths}
function expandGap(id){expanded=expanded===id?null:id;root.classList.add('rm-expanding');clearTimeout(expandTimer);expandTimer=setTimeout(()=>root.classList.remove('rm-expanding'),1500);let old=window.scrollY;renderTrack();window.scrollTo({top:old,behavior:'instant'})}
async function jumpGap(id) {
  try {
    const gap = G.get(id) || await loadTaskDetail(id);
    if (!groups.has(gap.map_route)) {
      openGap(id);
      return;
    }
    if (currentTrack !== gap.map_route) {
      enterTrack(gap.map_route, id);
      return;
    }
    localFilter = 'all';
    localSearch = '';
    expanded = id;
    await refreshTrack({focus: id});
  } catch {
    openGap(id);
  }
}
root.addEventListener('click',e=>{let el=e.target.closest('button,[data-track],[data-row],[data-goal]');if(!el){if(e.target.closest('#rm-board')&&focus)setFocus(null);return}if(el.dataset.goal&&!topic){enterTrack('__goal',endpointId);return}if(el.dataset.direction){horizontal=el.dataset.direction==='horizontal';directionChosen=true;try{localStorage.setItem(directionKey,el.dataset.direction)}catch{}syncDirection();renderBoard();return}if(el.dataset.cards){compact=el.dataset.cards==='compact';root.querySelectorAll('[data-cards]').forEach(x=>x.classList.toggle('active',x===el));renderBoard();return}if(el.dataset.focus){setFocus(el.dataset.focus);return}if(el.id==='clear-focus'){setFocus(null);return}if(el.id==='chain-toggle'){onlyChain=!onlyChain;renderBoard();renderFocus();return}if(el.id==='back-overview'){goOverview();return}if(el.dataset.enter){enterTrack(el.dataset.enter);return}if(el.dataset.nav){enterTrack(el.dataset.nav);return}if(el.dataset.openGap){openGap(el.dataset.openGap);return}if(el.dataset.gapJump){jumpGap(el.dataset.gapJump);return}if(el.dataset.resultGap){jumpGap(el.dataset.resultGap);return}if(el.dataset.resultTrack){enterTrack(el.dataset.resultTrack);return}if(el.dataset.program)return;if(el.dataset.trackPage){trackPage=Number(el.dataset.trackPage);refreshTrack();return}if(el.dataset.filter){localFilter=el.dataset.filter;trackPage=1;if(localFilter==='chain'&&!expanded)expanded=trackData.gaps.find(g=>g.role==='target')?.id||trackData.gaps[0]?.id;refreshTrack({focus: localFilter==='chain'?expanded:null});return}if(el.dataset.view){indexMode=el.dataset.view==='index';renderTrack();return}if(el.dataset.index){expandGap(el.dataset.index);return}if(el.dataset.row){expandGap(el.dataset.row);return}if(el.dataset.track){setFocus(el.dataset.track);return}});
root.addEventListener('dblclick',e=>{let el=e.target.closest('[data-track]');if(el&&!e.target.closest('button'))enterTrack(el.dataset.track)});root.addEventListener('keydown',e=>{if((e.key==='Enter'||e.key===' ')&&e.target.matches('[data-track],[data-row],[data-goal]')){e.preventDefault();e.target.click()}});
root.addEventListener('pointerover',e=>{let card=e.target.closest('[data-track]');if(card&&!focus&&hover!==card.dataset.track){hover=card.dataset.track;paintBoard()}});root.addEventListener('pointerout',e=>{let card=e.target.closest('[data-track]');if(card&&!focus&&!card.contains(e.relatedTarget)){hover=null;paintBoard()}});
root.querySelector('#rm-state').addEventListener('change', e => { globalFilter = e.target.value; renderBoard(); });
root.addEventListener('input', e => {
  if (e.target.id === 'track-search') {
    localSearch = e.target.value;
    trackPage = 1;
    clearTimeout(trackSearchTimer);
    trackSearchTimer = setTimeout(() => refreshTrack(), 250);
  }
  if (e.target.id !== 'rm-search') return;
  const q = e.target.value.trim().toLowerCase().slice(0, 500);
  const box = root.querySelector('#rm-search-results');
  const request = ++globalSearchRequest;
  clearTimeout(globalSearchTimer);
  box.replaceChildren();
  if (!q) return;
  globalSearchTimer = setTimeout(async () => {
    try {
      const data = await loadTaskPage({q, limit: 24});
      if (request !== globalSearchRequest) return;
      const routes = tracks.filter(t => (t.id + ' ' + t.title[lang]).toLowerCase().includes(q));
      box.append(element('span', data.total + ' ' + tr('条命题匹配','matching lemmas')));
      for (const [label, key, id] of [
        ...routes.map(t => [t.title[lang], 'resultTrack', t.id]),
        ...data.gaps.map(gap => [gap.id, 'resultGap', gap.id]),
      ]) {
        const button = element('button', label);
        button.dataset[key] = id;
        box.append(button);
      }
      const lemmaDisclosure = dom.lemmaSearch?.closest?.('details');
      if (data.total > data.gaps.length && lemmaDisclosure) {
        const more = element('button', tr('查看全部匹配','See all matches'));
        more.onclick = () => {
          dom.lemmaSearch.value = q;
          lemmaDisclosure.open = true;
          chooseProgram('');
          if (!appState.lemmaListRequested) setPage(1);
          lemmaDisclosure.scrollIntoView({block:'start'});
        };
        box.append(more);
      }
      renderMathIn(box, { inlineOnly: true });
    } catch {
      if (request === globalSearchRequest) box.textContent = strings.failure;
    }
  }, 250);
});
window.addEventListener('hashchange',()=>{if(initialized)renderRoute()});window.addEventListener('resize',()=>{if(!directionChosen&&horizontal!==wideDirection()){horizontal=wideDirection();syncDirection()}if(currentTrack)drawRail(currentTrack);else if(horizontal!==root.querySelector('#rm-board')?.classList.contains('horizontal')&&window.innerWidth>640||horizontal&&window.innerWidth<=640&&root.querySelector('#rm-board')?.classList.contains('horizontal'))renderBoard();else drawBoard()});


function update(incoming, counts, total) {
 routeMetrics = counts;
 totalTasks = total;
 tracks=incoming.length?incoming:[...(dom.programs?.keys() || [])].map(key=>({id:'program-'+key,title:{zh:programName(key),en:programName(key)},description:{zh:'查看该研究方向的命题。',en:'Explore statements in this research area.'},feeds:[]}));
 T=new Map(tracks.map(t=>[t.id,t]));
 for (const key of [...T.keys(), '__core', '__goal']) if (!groups.has(key)) groups.set(key, []);
 upstream=new Map(tracks.map(t=>[t.id,[]]));for(const t of tracks)for(const f of t.feeds||[])upstream.get(f)?.push(t.id);distance.clear();tracks.forEach(t=>dist(t.id));
 const goal=root.querySelector('#rm-goal');
 goal.innerHTML=topic?`<strong>${esc(goalTitle())}</strong>`:`<strong>${esc(tr('强哥德巴赫猜想 · 每个偶数 n ≥ 4 可表为 p + q','Strong Goldbach conjecture · every even n ≥ 4 is p + q'))}</strong><small>${tracks.length} ${tr('条研究路线','research routes')} · ${totalTasks} ${tr('条命题','statements')}</small><button class="goal-core" data-enter="__core">${tr('核心主干引理','Core lemmas')} (${metrics('__core').total}) ↗</button>`;
 renderMathIn(goal, { inlineOnly: true });
 if(!topic){goal.dataset.goal='1';goal.tabIndex=0}
 if(!initialized){initialized=true;renderRoute();return}
 if(currentTrack) {
   if (document.activeElement?.id !== 'track-search') refreshTrack({preserve:true});
 } else {renderBoard();renderFocus()}
}
return {update,setProgram(value){field=value;if(initialized&&!currentTrack)renderBoard()},clearFocus(){if(!focus||currentTrack)return false;setFocus(null);return true}};
}
