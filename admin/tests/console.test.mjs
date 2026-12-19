import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { createInterface } from 'node:readline'
import { mkdir } from 'node:fs/promises'
import { resolve } from 'node:path'
import { test } from 'node:test'
import { chromium } from 'playwright-core'

const screenshots = process.env.CONSOLE_SCREENSHOTS
test('Goldbach console against a temporary Python site', {timeout: 110000}, async t => {
  const server = spawn(process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3'), ['-B', 'tests/server.py'])
  const log = []
  server.stderr.on('data', chunk => log.push(chunk.toString()))
  const exited = once(server,'exit')
  t.after(async () => {
    server.stdin.end()
    if ((await exited)[0]) assert.fail(log.join('').slice(-1200))
  })
  const input = createInterface({input:server.stdout})
  const [line] = await Promise.race([once(input,'line'), exited.then(()=>{throw Error('Fixture stopped')})])
  const fixture = JSON.parse(line)
  const browser = await chromium.launch(process.env.CHROME_PATH ? {executablePath:process.env.CHROME_PATH} : {channel:'chrome'})
  t.after(async ()=>browser.close())
  const page = await browser.newPage({viewport:{width:1440,height:980},locale:'zh-CN'})
  page.setDefaultTimeout(6500)
  const failures = []
  const requests = []
  const overviewViews = []
  const dispatchViews = []
  page.on('pageerror',e=>failures.push(e.message))
  page.on('response',res=>{
    if (res.status()>=400 && ![401,403].includes(res.status())) failures.push(res.status()+' '+new URL(res.url()).pathname)
  })
  page.on('request',req=>{
    const url = new URL(req.url())
    requests.push(url.pathname)
    if (url.pathname==='/api/v1/console/overview') overviewViews.push(url.searchParams.get('view'))
    if (url.pathname==='/api/v1/console/dispatch') dispatchViews.push(url.searchParams.get('view'))
    if (url.origin!==fixture.url || url.href.includes('gb_')) failures.push('Unexpected outgoing request')
    if (!url.pathname.startsWith('/api/v1/') && req.headers()['x-goldbach-token']) failures.push('Unexpected auth header')
  })
  const snap = async (name, fullPage=false)=>{
    if (!screenshots) return
    await mkdir(screenshots,{recursive:true})
    if (fullPage) await page.evaluate(()=>window.scrollTo(0,0))
    await page.screenshot({path:resolve(screenshots,name+'.png'), fullPage,animations:'disabled'})
  }
  const button = name=>page.getByRole('button',{name,exact:true})
  const modal = page.getByRole('dialog')
  const metrics = modal.getByRole('region',{name:'CI 作业指标'})
  async function queryJob(id) {
    await page.getByLabel('作业 ID',{exact:true}).fill(id)
    const start = requests.length
    await button('查询作业').click()
    await modal.getByText(id,{exact:true}).waitFor()
    assert.deepEqual(requests.slice(start).filter(p=>p.startsWith('/api/')),['/api/v1/jobs/'+id])
  }
  async function checkJobMetrics(name) {
    await queryJob('job_0005')
    await metrics.getByText(/失败阶段 · 回放/).waitFor()
    assert.equal(await metrics.getByRole('progressbar',{name:'编译 Compile'}).getAttribute('value'),'1')
    assert.equal(await metrics.getByRole('progressbar',{name:'回放 Replay'}).getAttribute('value'),'0.375')
    for (const value of ['37.5%','模块 3 / 4','字节 3,072 / 8,192','降档 0 次','1j1t','3,456.5 MB','0 MB','18,420 ms']) {
      assert.ok(await metrics.getByText(value,{exact:true}).count(),value)
    }
    assert.ok(await modal.evaluate(el=>el.scrollWidth<=el.clientWidth+1))
    await snap(name)
    await modal.getByText('作业结果',{exact:true}).click()
    assert.equal(JSON.parse(await modal.locator('pre').innerText()).error_code,'oom_killed')
    await page.keyboard.press('Escape')
  }
  const nav = id=>page.locator('nav a[href="#'+id+'"]')
  async function visit(id) {
    if (page.viewportSize().width<=950) await button('展开导航').click()
    await nav(id).click()
    await page.locator('nav a[aria-current=page][href="#'+id+'"]').waitFor({state:'attached'})
    await page.waitForFunction(()=>!document.querySelector('.page .spin'))
    assert.equal(await page.locator('.page .error').count(),0,'Error on '+id)
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'Horizontal overflow on '+id)
  }
  async function login(token) {
    await page.locator('#access').fill(token)
    await button('进入控制台').click()
  }
  const shell = await page.goto(fixture.url+'/admin/')
  assert.equal(shell.headers()['cache-control'],'no-store')
  for (const selector of ['script[type=module]', 'link[rel=stylesheet]']) {
    const url = await page.locator(selector).evaluate(el => el.src || el.href)
    assert.match(url, /\/admin\/console\.(css|js)\?v=[a-f0-9]{8}$/)
    assert.equal((await page.request.get(url)).headers()['cache-control'], 'public, max-age=604800')
  }
  assert.equal((await page.request.head(fixture.url+'/admin')).status(),200)
  assert.equal((await page.request.get(fixture.url+'/admin/src/main.tsx')).status(),404)
  assert.equal((await page.request.get(fixture.url+'/admin/console.js.map')).status(),404)
  await button('进入控制台').waitFor()
  await snap('login')
  await login(fixture.submit)
  await page.getByText(/此令牌没有管理权限/).waitFor()
  await login(fixture.publish)
  await page.locator('.plot').waitFor()
  assert.equal(overviewViews.at(-1),'dashboard')
  await visit('workers')
  await page.getByRole('heading',{name:'公开作业调度'}).waitFor()
  await page.getByRole('table',{name:'未完成作业时长'}).waitFor()
  assert.equal(await page.getByText('全部作业调度').count(),0)
  await visit('submissions')
  await queryJob('job_0005')
  assert.equal(await metrics.count(),0)
  assert.equal(await modal.getByText('作业结果').count(),0)
  await page.keyboard.press('Escape')
  for(const id of ['traffic','tokens','audit','permissions','ratings','exchange','records']) assert.equal(await nav(id).count(),0)
  await page.evaluate(()=>{location.hash='traffic'})
  await page.getByText(/该页面不存在/).waitFor()
  await page.evaluate(()=>{location.hash='tokens'})
  await page.getByText(/该页面不存在/).waitFor()
  await button('退出登录').click()
  await login(fixture.admin)
  await nav('audit').waitFor()
  await nav('traffic').waitFor()
  assert.equal(await nav('tokens').count(),0)
  await button('退出登录').click()
  const homeStart = requests.length
  await login(fixture.super_admin)
  await page.locator('.recent tbody tr').first().waitFor()
  await page.mouse.move(1,1)
  await snap('overview',true)
  for (const name of ['7 天','30 天','24 小时']) {
    await Promise.all([
      page.waitForResponse(r=>new URL(r.url()).pathname==='/api/v1/console/overview'),
      button(name).click(),
    ])
    await page.locator('.plot').waitFor()
    await page.locator('.plot').press('ArrowRight')
    await page.locator('.tooltip').waitFor()
  }
  assert.deepEqual(overviewViews.slice(-4),Array(4).fill('dashboard'))
  assert.equal(requests.slice(homeStart).filter(p=>p==='/api/v1/console/overview').length,4)
  assert.ok(!requests.slice(homeStart).includes('/api/v1/console/submissions'))
  await page.locator('.recent .task-ref').first().click()
  await modal.getByText('job_0001').waitFor()
  await page.keyboard.press('Escape')
  const pages = ['progress','rankings','desks','routes','tasks','flags','submissions','workers','runtime','traffic','policy','tokens','permissions','ratings','exchange','records','audit']
  for (const id of pages) {
    const before = requests.length
    await visit(id)
    if (id==='progress') {
      await page.getByRole('heading',{name:'各桌解题进度'}).waitFor()
      assert.equal(overviewViews.at(-1),'progress')
      assert.deepEqual(requests.slice(before).filter(p=>p.startsWith('/api/v1/')),['/api/v1/console/overview'])
    }
    if (id==='tasks' || id==='routes') {
      const picker = page.getByRole('combobox',{name:id==='tasks'?'研究桌':'所属研究桌',exact:true})
      await picker.locator('option[value="goldbach"]').waitFor({state:'attached'})
      assert.deepEqual(requests.slice(before).filter(p=>p.startsWith('/api/v1/')),['/api/v1/'+id])
    }
    if (id==='workers') {
      await page.getByRole('heading',{name:'全部作业调度'}).waitFor()
      await page.getByRole('heading',{name:'CI v4 作业阶段'}).waitFor()
      for (const label of ['待派发','等待重试','已派发','运行中']) {
        await page.locator('.op-bar').getByText(label,{exact:true}).waitFor()
      }
      const ages = page.getByRole('table',{name:'未完成作业时长'})
      await ages.getByRole('columnheader',{name:'至少 24 小时'}).waitFor()
      await ages.getByRole('cell',{name:'v4 待派发'}).waitFor()
      await ages.getByRole('cell',{name:'v4 运行中'}).waitFor()
      assert.equal(dispatchViews.at(-1),'active')
      assert.deepEqual(requests.slice(before).filter(p=>p.startsWith('/api/v1/')),['/api/v1/console/dispatch'])
    }
    if (id==='traffic') {
      await page.getByRole('heading',{name:'小时级流量与计费趋势'}).waitFor()
      await page.getByRole('table',{name:'小时级流量与计费明细'}).waitFor()
      assert.deepEqual(requests.slice(before).filter(p=>p.startsWith('/api/v1/')),['/api/v1/console/traffic'])
      await Promise.all([
        page.waitForResponse(r=>new URL(r.url()).pathname==='/api/v1/console/traffic' && new URL(r.url()).searchParams.get('range')==='72h'),
        button('72 小时').click(),
      ])
      await button('计费 ¥').click()
      await page.locator('.plot').press('ArrowLeft')
      await page.locator('.tooltip').waitFor()
      await page.getByRole('button',{name:/^Top 接口/}).click()
      const epTable = page.getByRole('table',{name:'Top 耗流接口'})
      await epTable.getByText('/api/catalogue-status (bare)',{exact:true}).waitFor()
      await page.getByRole('button',{name:/^Top 来源 IP/}).click()
      const clTable = page.getByRole('table',{name:'Top 耗流来源 IP'})
      await clTable.getByText('203.0.113.42',{exact:true}).waitFor()
      await page.getByRole('button',{name:/^小时明细/}).click()
      await page.getByRole('table',{name:'小时级流量与计费明细'}).waitFor()
    }
    if (id==='runtime') {
      const times = page.getByRole('table',{name:'各类请求耗时'})
      await times.getByRole('cell',{name:'管理控制台'}).waitFor()
      await times.getByRole('cell',{name:'控制平面'}).waitFor()
      await times.getByRole('columnheader',{name:'其中 429'}).waitFor()
      await times.getByRole('columnheader',{name:'5xx'}).waitFor()
      await button(/^慢请求/).click()
      const slow = page.getByRole('table',{name:'慢请求分段耗时'})
      const callback = slow.getByRole('row').filter({hasText:'CI 回调'})
      await callback.getByText('61.75 s',{exact:true}).waitFor()
      await callback.getByText('250 ms',{exact:true}).waitFor()
      await callback.getByText('500 ms',{exact:true}).waitFor()
      await slow.getByRole('columnheader',{name:'超过 60 秒'}).waitFor()
      await snap('runtime-slow',true)
      await button(/^处理中 · /).click()
      const active = page.getByRole('table',{name:'处理中的请求'})
      await active.getByRole('columnheader',{name:'最长持续'}).waitFor()
      const inFlight = await active.locator('tbody tr').first().getByRole('cell').allTextContents()
      assert.equal(inFlight[0],'CI 回调')
      assert.equal(inFlight[2],'2')
      assert.deepEqual(inFlight.slice(-4),['0','1','1','0'])
      await snap('runtime-active',true)
      await button('全部请求').click()
      await times.waitFor()
      const gateway = page.getByRole('table',{name:'网关连接'})
      await gateway.getByRole('cell',{name:'7 / 64'}).waitFor()
      await gateway.getByRole('cell',{name:'3.9 ms'}).waitFor()
      await gateway.getByRole('columnheader',{name:'过载拒绝'}).waitFor()
      const load = page.getByRole('table',{name:'网关负载'})
      const recent = load.getByRole('row').filter({hasText:'上次刷新后'})
      await load.getByRole('cell',{name:'25.0%'}).waitFor()
      assert.equal(await recent.count(),0)
      const snapshots = page.getByRole('table',{name:'研究桌快照'})
      await snapshots.getByRole('cell',{name:'前台请求'}).waitFor()
      await snapshots.getByRole('cell',{name:'后台预热'}).waitFor()
      assert.equal(requests.slice(before).filter(p=>p==='/health').length,1)
      await page.route(fixture.url+'/api/metrics',async route=>{
        const metrics = await (await route.fetch()).json()
        Object.assign(metrics.gateway,{uptime_seconds:150,busy_ms:3200000,pending_ms:153900,saturated_ms:7000,
          started:1512,wait_ms:153900})
        await route.fulfill({json:metrics})
      }, {times:1})
      const refresh = requests.length
      await Promise.all([
        page.waitForResponse(fixture.url+'/health'), page.waitForResponse(fixture.url+'/api/metrics'),
        button('刷新数据').click(),
      ])
      await page.waitForFunction(()=>!document.querySelector('.page .spin'))
      assert.equal(requests.slice(refresh).filter(p=>p==='/health').length,1)
      await recent.waitFor()
      assert.deepEqual(await recent.getByRole('cell').allTextContents(),['上次刷新后','50 s','50.0%','3','5 s','10.0%'])
      await load.getByText('2 分 30 秒',{exact:true}).waitFor()
      await snap('runtime-gateway',true)
      await button(/^处理中 · /).click()
      for (const compatible of ['idle','legacy']) {
        await page.route(fixture.url+'/api/metrics', async route=>{
          const metrics = await (await route.fetch()).json()
          if (compatible==='idle') metrics.inflight = {}
          else {
            delete metrics.inflight
            delete metrics.gateway.busy_ms
          }
          await route.fulfill({json:metrics})
        }, {times:1})
        await button('刷新数据').click()
        if (compatible==='idle') {
          await page.getByText('采样时没有正在处理的请求。').waitFor()
          await load.waitFor()
          assert.equal(await recent.count(),0)
        } else {
          await times.waitFor()
          await gateway.waitFor()
          assert.equal(await load.count(),0)
          assert.equal(await button(/^处理中 · /).count(),0)
          await button('全部请求').click()
        }
      }
    }
    if(['progress','desks','tasks','runtime','submissions','workers','policy'].includes(id)) await snap(id,id==='runtime'||id==='workers')
  }
  const linked = requests.length
  await page.evaluate(()=>{ location.hash='tasks?desk=goldbach&status=open&ready_only=1' })
  await page.locator('.rs-task').first().waitFor()
  const desk = page.getByRole('combobox',{name:'研究桌',exact:true})
  assert.equal(await desk.inputValue(),'goldbach')
  assert.equal(await page.getByLabel('任务状态').inputValue(),'open')
  assert.ok(await page.getByLabel('仅就绪').isChecked())
  await button('下一页').click()
  await page.getByText(/^2 \/ \d+$/).waitFor()
  assert.equal(await desk.inputValue(),'goldbach')
  assert.deepEqual(requests.slice(linked).filter(p=>p.startsWith('/api/v1/')),['/api/v1/tasks','/api/v1/tasks'])
  // An older service ignores view=console, so the picker still needs its original lookup.
  const oldRoutes = url=>url.pathname==='/api/v1/routes' && url.searchParams.get('view')==='console'
  await page.route(oldRoutes, async route=>{
    const url = new URL(route.request().url())
    url.searchParams.delete('view')
    await route.fulfill({response:await route.fetch({url:url.href})})
  })
  const fallback = requests.length
  await visit('routes')
  const pending = page.locator('tr').filter({hasText:'筛法与素数分布'})
  await pending.waitFor()
  assert.deepEqual(requests.slice(fallback).filter(p=>p.startsWith('/api/v1/')),['/api/v1/routes','/api/v1/desks'])
  await page.unroute(oldRoutes)
  await pending.getByText('通过',{exact:true}).click()
  await button('通过路线').click()
  await pending.getByText('已通过').waitFor()
  await visit('tasks')
  await page.locator('.rs-task').first().click()
  await modal.getByText('提交记录').waitFor()
  await modal.getByText('提交记录').click()
  await page.getByRole('heading',{name:'全部提交'}).waitFor()
  await button('重置').click()
  await page.locator('tbody tr').first().getByText('验证中').waitFor()
  await page.locator('.task-ref').first().click()
  await modal.getByText('job_0001').waitFor()
  await button('取消提交').click()
  await button('确认取消').click()
  await page.locator('tbody tr').first().getByText('已取消').waitFor()
  await button('CI 作业队列').click()
  await page.getByLabel('作业状态').selectOption('active')
  await page.locator('tbody tr').first().getByText('job_0002').click()
  await modal.getByText('验证证明').waitFor()
  assert.equal(await metrics.count(),0)
  await page.keyboard.press('Escape')
  await checkJobMetrics('ci-job')
  await queryJob('job_0004')
  assert.deepEqual(await metrics.locator('.ci-progress b').allTextContents(),['0%','—'])
  assert.equal(await metrics.getByRole('progressbar').count(),1)
  assert.deepEqual(await metrics.locator('dd').allTextContents(),['0 MB','—','0 ms'])
  await metrics.getByText('模块 — / 4').waitFor()
  await page.keyboard.press('Escape')
  await queryJob('job_batch')
  await metrics.getByText(/仅显示触发作业结束的子项/).waitFor()
  await metrics.getByText(/失败阶段 · 检查命题/).waitFor()
  await snap('ci-job-batch')
  await page.keyboard.press('Escape')
  await visit('flags')
  await button('审核').click()
  await button('通过').waitFor()
  await snap('flags')
  await button('通过').click()
  await button('确认通过').click()
  await modal.waitFor({state:'hidden'})
  await visit('records')
  await page.getByText('爱发电订单').waitFor()
  for (const section of ['追加证明','生效中封禁','违规计数','治理事件','积分调整']) {
    await button(section).click()
    await page.waitForFunction(()=>!document.querySelector('.page .spin'))
  }
  await visit('permissions')
  await button('恢复').click()
  await button('确认恢复').click()
  await modal.waitFor({state:'hidden'})
  await page.getByLabel('标记权范围').selectOption('1')
  await page.locator('tbody').getByText('已恢复',{exact:true}).waitFor()
  await visit('ratings')
  await page.getByText('题干清晰，拆解粒度很适合形式化入门。').waitFor()
  await page.getByText('边界条件明确，仅依赖基础数论引理。').waitFor()
  await button('评价标签阈值').click()
  await modal.getByRole('button', { name: '保存配置' }).click()
  await modal.waitFor({ state: 'hidden' })
  await visit('exchange')
  await page.getByText('主弧估计思路').waitFor()
  await button('编辑').click()
  await modal.getByLabel(/摘要/).fill('更新后的 AI 交流摘要')
  await modal.getByLabel('GitHub PR 链接').fill('https://github.com/Goldbach-Proofs/goldbach-proofs/pull/456')
  await button('保存修改').click()
  await modal.waitFor({state:'hidden'})
  await page.getByText('更新后的 AI 交流摘要').waitFor()
  await button('停用功能').click()
  await button('确认停用').click()
  await modal.waitFor({state:'hidden'})
  await page.getByText('已停用',{exact:true}).waitFor()
  await button('启用功能').click()
  await button('确认启用').click()
  await modal.waitFor({state:'hidden'})
  await page.getByText('已启用',{exact:true}).waitFor()
  await page.getByRole('button',{name:/禁言管理/}).click()
  await page.getByText('spam-bot',{exact:true}).waitFor()
  await button('解除禁言').click()
  await button('确认解禁').click()
  await modal.waitFor({state:'hidden'})
  await visit('tokens')
  await button('签发令牌').click()
  await modal.getByLabel('持有人用户名').fill('test-editor')
  await modal.getByRole('checkbox',{name:/研究发布与审核/}).check()
  await button('核对权限').click()
  await button('确认签发令牌').click()
  const generated = await modal.getByLabel('新令牌').inputValue()
  assert.ok(generated.startsWith('gb_'))
  await page.keyboard.press('Escape')
  await button('我已保存，关闭').click()
  const issued = page.locator('tr').filter({hasText:'test-editor'})
  await issued.getByText('调整权限').click()
  await modal.getByRole('checkbox',{name:/研究发布与审核/}).uncheck()
  await button('核对权限').click()
  await button('确认调整权限').click()
  await modal.waitFor({state:'hidden'})
  await issued.getByText('研究发布与审核').waitFor({state:'detached'})
  await issued.getByText('撤销').click()
  await button('确认撤销令牌').click()
  await issued.getByText('已撤销',{exact:true}).waitFor()
  assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0)
  await button('退出登录').click()
  await login(generated)
  await page.getByText(/令牌已被撤销/).waitFor()
  await page.route(fixture.url+'/admin/', async route => {
    const response = await route.fetch()
    const body = (await response.text()).replace('<body>', '<body><aside role="status">STAGING</aside>')
    await route.fulfill({response, body})
  })
  await page.reload()
  await page.setViewportSize({width:390,height:844})
  await button('进入控制台').waitFor()
  await snap('mobile-login')
  await login(fixture.super_admin)
  await page.locator('.recent tbody tr').first().waitFor()
  await button('展开导航').click()
  for (const height of [40, 79, 58]) {
    await page.locator('body > aside').evaluate((el, h) => el.style.height = h+'px', height)
    await page.waitForFunction(() => {
      const banner = document.querySelector('body > aside').getBoundingClientRect()
      const rail = document.querySelector('.rail').getBoundingClientRect()
      return rail.top === banner.bottom && rail.bottom === innerHeight
    })
  }
  await page.keyboard.press('Escape')
  await snap('mobile',true)
  for (const id of ['overview',...pages]) {
    await visit(id)
    if(id==='submissions') await checkJobMetrics('mobile-ci-job')
    if(id==='runtime') {
      await button(/^慢请求/).click()
      await page.getByRole('table',{name:'慢请求分段耗时'}).waitFor()
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1))
      await snap('mobile-slow',true)
      await button(/^处理中 · /).click()
      await page.getByRole('table',{name:'处理中的请求'}).waitFor()
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1))
      await snap('mobile-active',true)
    }
  }
  await page.reload()
  await button('进入控制台').waitFor()
  assert.equal(await page.locator('#access').inputValue(),'')
  assert.deepEqual(failures,[])
})
