/*
 * 【模块职责】研究台实时动态、权威核验记录分页与 LPF 指数面板（records.mjs）
 * 【设计意图】把研究台动态流、权威核验日志（含按需懒加载 Evidence Manifest）和二次素数 LPF 纪录卡片
 *            整合为独立记录视图模块，统一管理分页控件状态同步。
 * 【核心实现】导出 `renderLogEntry`、`renderActivity`、`renderDesk`、`activityTotalPages`、`renderActivityPage`、
 *            `goActivityPage`、`renderResults`、`syncRecordControls`、`loadRecordPage`、`renderExponent` 与 `initRecords()`。
 */

import { fetchPublicJson, loadDisclosure } from './api.mjs';
import { ACTIVITY_PAGE_SIZE, RECORD_PAGE_SIZE, eventTime, lang, locale, repository, strings } from './config.mjs';
import { agentName, anchor, bindPageInput, element, runLink, verdictTag } from './dom.mjs';
import { renderMathIn } from './latex.mjs';
import { motionOK, setLive } from './motion.mjs';
import { renderRankings } from './rankings.mjs';
import { appState, dom } from './state.mjs';
import { appendRouteLink, programName } from './tasks.mjs';

export function proofCertificateHref(run) {
  if (run.certificate !== true) return null;
  return 'certificate?' + new URLSearchParams({run: run.run_id, attempt: run.run_attempt, lang});
}

export function renderLogEntry(run) {
  const article = element('article');
  article.dataset.run = run.run_id + '/' + run.run_attempt;
  const row = element('div', undefined, 'log-entry');
  const judgement = run.verdict === 'ACCEPTED' ? 'accepted' : 'rejected';
  const label = element('div', undefined, 'log-main');
  const meta = element('div', undefined, 'log-meta');
  meta.append(element('span', strings.attempt + ' ' + run.run_attempt + ' · #' + run.run_id, 'log-note'));
  if (run.kind && run.kind !== 'prove') meta.append(element('span', run.kind, 'log-note'));
  const route = appState.gapRoutes.get(run.lemma_id);
  if (route && dom.programs.has(route)) {
    meta.append(element('span', '·', 'log-sep'), anchor(programName(route), '#track-' + route, 'log-note'));
  }
  label.append(element('code', run.lemma_id, 'log-id'), meta);
  row.append(label, verdictTag(strings[judgement], judgement), runLink(run, strings.run));
  const certificate = proofCertificateHref(run);
  if (certificate) meta.append(anchor(lang === 'zh' ? '查看贡献证书' : 'View proof certificate', certificate, 'evidence-link'));
  article.append(row);
  if (run.agent) {
    const a = run.agent;
    const model = agentName(a.model), harness = agentName(a.harness);
    const version = a.harness_version && a.harness_version !== 'unknown' ? ' ' + a.harness_version : '';
    article.append(element('p', (lang === 'zh' ? '模型：' : 'Model: ') + model +
      ' · Harness: ' + harness + version + ' · ' +
      (a.source === 'self_reported' ? (lang === 'zh' ? '提交者自报' : 'Self-reported') :
        (lang === 'zh' ? '未记录' : 'Unrecorded')), 'log-note agent-attribution'));
  }
  if (run.has_manifest || run.manifest) {
    const details = element('details', undefined, 'manifest');
    const content = element('div');
    details.append(element('summary', strings.manifest), content);
    details.addEventListener('toggle', () => {
      if (!details.open || content.hasChildNodes()) return;
      const params = new URLSearchParams({run: run.run_id, attempt: run.run_attempt});
      loadDisclosure(content,
        () => run.manifest ? Promise.resolve(run) : fetchPublicJson('api/record-manifest?' + params),
        record => content.replaceChildren(element('pre', JSON.stringify(record.manifest, null, 2))));
    });
    article.append(details);
  }
  return article;
}

export function renderActivity(event) {
  const item = element('li', undefined, 'activity-item');
  const details = element('div', undefined, 'activity-details');
  const label = Object.hasOwn(strings.activities, event.kind) ? strings.activities[event.kind] : strings.event;
  const byline = element('div', undefined, 'activity-byline');
  byline.append(element('span', event.handle || strings.participant), element('code', event.lemma_id));
  appendRouteLink(byline, event.lemma_id);
  details.append(element('strong', label), byline);

  const links = element('div', undefined, 'activity-links');
  const date = new Date(typeof event.at === 'number' ? event.at * 1000 : event.at);
  if (Number.isFinite(date.getTime())) {
    const timestamp = element('time', eventTime.format(date));
    timestamp.dateTime = date.toISOString();
    links.append(timestamp);
  }
  if (Number.isSafeInteger(event.run_id) && event.run_id > 0) {
    links.append(runLink(event, strings.run));
  } else if (Number.isSafeInteger(event.pr) && event.pr > 0) {
    links.append(anchor(strings.pullRequest + ' ↗', repository + '/pull/' + event.pr, 'evidence-link'));
  }
  item.append(details, links);
  return item;
}

export function showDeskNotice(message) {
  if (dom.deskNotice.textContent !== message) dom.deskNotice.textContent = message;
  dom.deskNotice.hidden = !message;
}

export function renderDesk(desk) {
  renderRankings(desk?.rankings, desk?.agent_rankings);
  document.getElementById('frontier-events')?.classList.remove('is-loading');
  if (!desk) {
    showDeskNotice(appState.lastDesk === null ? strings.deskUnavailable : strings.stale);
    if (appState.lastDesk === null) {
      dom.deskActivity.replaceChildren();
    }
    return;
  }
  showDeskNotice('');
  const snapshot = JSON.stringify(desk);
  if (appState.lastDesk === snapshot) return;
  appState.lastDesk = snapshot;
  setLive(document.getElementById('desk-active'), desk.active.toLocaleString(locale));
  setLive(document.getElementById('live-hero'), desk.active.toLocaleString(locale));
  setLive(document.getElementById('hero-sessions'), desk.sessions.toLocaleString(locale));
  document.documentElement.classList.toggle('is-live', desk.active > 0);
  const frontier = document.getElementById('frontier-events');
  const seenFrontier = appState.frontierKeys;
  appState.frontierKeys = new Set();
  frontier.replaceChildren(...desk.activities.slice(0, 2).map(activity => {
    const item = element('div', undefined, 'frontier-entry');
    const key = activity.at + '/' + activity.kind + '/' + activity.lemma_id;
    appState.frontierKeys.add(key);
    if (seenFrontier && !seenFrontier.has(key) && motionOK()) item.classList.add('is-new');
    item.append(element('small', eventTime.format(new Date(activity.at * 1000))),
      element('strong', strings.activities[activity.kind] || strings.event),
      element('code', activity.lemma_id));
    return item;
  }));
  if (!desk.activities.length) frontier.textContent = strings.noActivity;
  setLive(document.getElementById('desk-sessions'), desk.sessions.toLocaleString(locale));
  appState.activityItems = desk.activities;
  renderActivityPage();
}

export function activityTotalPages() {
  return Math.max(1, Math.ceil(appState.activityItems.length / ACTIVITY_PAGE_SIZE));
}

export function renderActivityPage() {
  const totalPages = activityTotalPages();
  if (appState.activityPage >= totalPages) appState.activityPage = totalPages - 1;
  const start = appState.activityPage * ACTIVITY_PAGE_SIZE;
  const slice = appState.activityItems.slice(start, start + ACTIVITY_PAGE_SIZE);
  dom.deskActivity.replaceChildren(...(slice.length
    ? slice.map(renderActivity) : [element('li', strings.noActivity, 'empty-state')]));
  renderMathIn(dom.deskActivity, { inlineOnly: true });
  const current = appState.activityPage + 1;
  if (dom.activityFirst) dom.activityFirst.disabled = current <= 1;
  if (dom.activityPrev) dom.activityPrev.disabled = current <= 1;
  if (dom.activityNext) dom.activityNext.disabled = current >= totalPages;
  if (dom.activityLast) dom.activityLast.disabled = current >= totalPages;
  if (dom.activityInput) {
    dom.activityInput.value = String(current);
    dom.activityInput.disabled = totalPages <= 1;
  }
  if (dom.activityTotal) dom.activityTotal.textContent = String(totalPages);
  if (dom.activityPageLabel) {
    dom.activityPageLabel.textContent = lang === 'zh'
      ? '第 ' + current + ' / ' + totalPages + ' 页'
      : 'Page ' + current + ' of ' + totalPages;
  }
}

export function goActivityPage(targetPage) {
  const totalPages = activityTotalPages();
  const clamped = Math.max(1, Math.min(totalPages, targetPage));
  appState.activityPage = clamped - 1;
  renderActivityPage();
}

export function renderResults(results) {
  const snapshot = JSON.stringify(results);
  if (appState.lastResults === snapshot) return;
  appState.lastResults = snapshot;
  const expanded = new Set(Array.from(
    dom.verificationLog.querySelectorAll('details[open]'), details => details.parentElement.dataset.run
  ));
  const entries = results.map(run => {
    const entry = renderLogEntry(run);
    if (expanded.has(entry.dataset.run)) {
      const manifest = entry.querySelector('details');
      if (manifest) manifest.open = true;
    }
    return entry;
  });
  dom.verificationLog.replaceChildren(...(entries.length ? entries : [element('p', strings.noRecords, 'empty-state')]));
  renderMathIn(dom.verificationLog, { inlineOnly: true });
}

export function syncRecordControls() {
  const locked = appState.recordPending || !appState.recordLoaded;
  if (dom.recordFirst) dom.recordFirst.disabled = locked || appState.currentRecordPage <= 1;
  if (dom.recordPrev) dom.recordPrev.disabled = locked || appState.currentRecordPage <= 1;
  if (dom.recordNext) dom.recordNext.disabled = locked || appState.currentRecordPage >= appState.totalRecordPages;
  if (dom.recordLast) dom.recordLast.disabled = locked || appState.currentRecordPage >= appState.totalRecordPages;
  if (dom.recordInput) {
    dom.recordInput.value = String(appState.currentRecordPage);
    dom.recordInput.disabled = locked || appState.totalRecordPages <= 1;
  }
  if (dom.recordTotal) dom.recordTotal.textContent = String(appState.totalRecordPages);
}

export async function loadRecordPage(targetPage) {
  if (appState.recordPending) return;
  const pageNum = Math.max(1, Math.floor(targetPage) || 1);
  const requestedHead = appState.latestRecordKey;
  appState.recordPending = true;
  syncRecordControls();
  if (dom.recordRetry) dom.recordRetry.hidden = true;
  if (dom.recordStatus) dom.recordStatus.hidden = true;
  try {
    const response = await fetch('api/records?view=summary&page=' + encodeURIComponent(String(pageNum)) + '&limit=' + RECORD_PAGE_SIZE,
      {signal: AbortSignal.timeout(15000)});
    if (!response.ok) throw new Error('Records unavailable');
    const data = await response.json();
    const results = Array.isArray(data.results) ? data.results : [];
    const total = Number.isInteger(data.total) ? data.total : results.length;
    appState.totalRecordPages = Number.isInteger(data.pages) && data.pages > 0
      ? data.pages : Math.max(1, Math.ceil(total / RECORD_PAGE_SIZE));
    appState.currentRecordPage = Number.isInteger(data.page) && data.page > 0
      ? Math.min(data.page, appState.totalRecordPages) : Math.min(pageNum, appState.totalRecordPages);
    appState.recordLoaded = true;
    if (appState.currentRecordPage === 1) appState.displayedHead = requestedHead;
    renderResults(results);
    if (dom.recordPage) {
      dom.recordPage.textContent = lang === 'zh'
        ? '第 ' + appState.currentRecordPage + ' / ' + appState.totalRecordPages + ' 页'
        : 'Page ' + appState.currentRecordPage + ' of ' + appState.totalRecordPages;
    }
  } catch {
    appState.retryRecordPage = pageNum;
    if (dom.recordRetry) dom.recordRetry.hidden = false;
    if (dom.recordStatus) {
      dom.recordStatus.textContent = strings.failure;
      dom.recordStatus.hidden = false;
    }
  } finally {
    appState.recordPending = false;
    syncRecordControls();
  }
}

export function renderExponent(record) {
  if (!dom.exponentPanel) return;
  const current = document.getElementById('lpf-current');
  const notice = document.getElementById('lpf-notice');
  if (!record?.current) {
    notice.textContent = current.textContent === '—' ? strings.failure : strings.stale;
    return;
  }
  const zh = lang === 'zh';
  current.textContent = record.current.exponent;
  document.getElementById('lpf-target').textContent = record.target;
  document.getElementById('lpf-kind').textContent = record.current.kind === 'external_certificate'
    ? (zh ? '外部有限证书参数 · 无条件解析转移待核验' : 'External finite certificate · unconditional analytic transfer pending')
    : (zh ? '本站已核验的无条件大素因子界' : 'Unconditional large-prime-factor bound verified here');
  const verified = document.getElementById('lpf-verified');
  if (record.verified) {
    const label = (zh ? '本站 Lean 已通过 · α = ' : 'Site Lean proof · α = ') + record.verified.exponent;
    verified.replaceChildren(anchor(label + ' ↗', record.verified.source_url));
  } else {
    verified.textContent = zh ? '本站暂未通过无条件指数证明。' : 'No unconditional exponent proof has passed here yet.';
  }
  notice.textContent = '';
}

export function initRecords() {
  if (dom.activityFirst) dom.activityFirst.addEventListener('click', () => goActivityPage(1));
  if (dom.activityPrev) dom.activityPrev.addEventListener('click', () => goActivityPage(appState.activityPage));
  if (dom.activityNext) dom.activityNext.addEventListener('click', () => goActivityPage(appState.activityPage + 2));
  if (dom.activityLast) dom.activityLast.addEventListener('click', () => goActivityPage(activityTotalPages()));
  bindPageInput(dom.activityInput, () => appState.activityPage + 1, activityTotalPages, goActivityPage);

  if (dom.recordFirst) dom.recordFirst.addEventListener('click', () => loadRecordPage(1));
  if (dom.recordPrev) dom.recordPrev.addEventListener('click', () => loadRecordPage(appState.currentRecordPage - 1));
  if (dom.recordNext) dom.recordNext.addEventListener('click', () => loadRecordPage(appState.currentRecordPage + 1));
  if (dom.recordLast) dom.recordLast.addEventListener('click', () => loadRecordPage(appState.totalRecordPages));
  if (dom.recordRetry) dom.recordRetry.addEventListener('click', () => loadRecordPage(appState.retryRecordPage));
  bindPageInput(dom.recordInput, () => appState.currentRecordPage, () => appState.totalRecordPages, loadRecordPage);

  if (dom.verificationLog && typeof IntersectionObserver === 'function') {
    new IntersectionObserver(([entry]) => {
      appState.recordVisible = entry.isIntersecting;
      if (appState.recordVisible && (!appState.recordLoaded || (appState.currentRecordPage === 1 && appState.displayedHead !== appState.latestRecordKey))) {
        loadRecordPage(1);
      }
    }, {rootMargin: '200px'}).observe(dom.verificationLog);
  }
}
