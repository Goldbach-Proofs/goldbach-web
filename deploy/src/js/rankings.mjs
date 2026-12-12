/*
 * 【模块职责】贡献者排行榜、AI 归因榜与渐进无限滚动（rankings.mjs）
 * 【设计意图】隔离全站最复杂的排行榜视图（小时榜/总榜/模型厂商/具体模型/Harness 五路数据源 +
 *            SVG 品牌图标懒加载 + IntersectionObserver 分页），不与其他页面状态耦合。
 * 【核心实现】导出 `ensureBrandSprite`、`agentBrandIcon`、`renderRankingRow`、`renderAgentRankingRow`、
 *            `seedRankingFeeds`、`mountProgressiveRankings`、`renderAgentColumns`、`selectRankingMode`、
 *            `renderRankings` 与事件绑定 `initRankings()`。
 */

import { RANKINGS_BATCH, eventTime, lang, locale, strings } from './config.mjs';
import { agentName, anchor, element, rankingTimeText, zhihuUrl } from './dom.mjs';
import { EASE_OUT, motionOK, placePill, staggerIn } from './motion.mjs';
import { appState, dom } from './state.mjs';

const SVG_NS = 'http://www.w3.org/2000/svg';
const XLINK_NS = 'http://www.w3.org/1999/xlink';
const BRAND_ICON_KEY = /^[a-z0-9][a-z0-9-]{0,31}$/;

export function ensureBrandSprite() {
  if (appState.brandSpritePromise || document.getElementById('agent-brand-sprite')) return;
  const assets = document.getElementById('rankings')?.dataset || {};
  const loadSprite = async url => {
    const response = await fetch(url);
    if (!response.ok) throw new Error('Could not load ranking sprite');
    return response.text();
  };
  appState.brandSpritePromise = loadSprite(assets.brandSprite || 'agent-icons.svg')
    .catch(error => {
      if (assets.brandSpriteFallback) return loadSprite(assets.brandSpriteFallback);
      throw error;
    })
    .then(markup => {
      if (!markup || document.getElementById('agent-brand-sprite')) return;
      const doc = new DOMParser().parseFromString(markup, 'image/svg+xml');
      const parsed = doc.documentElement;
      if (!parsed || parsed.localName !== 'svg' || doc.querySelector('parsererror')) return;
      const svg = document.importNode(parsed, true);
      svg.id = 'agent-brand-sprite';
      svg.setAttribute('aria-hidden', 'true');
      svg.style.position = 'absolute';
      svg.style.width = '0';
      svg.style.height = '0';
      svg.style.overflow = 'hidden';
      svg.style.pointerEvents = 'none';
      document.body.prepend(svg);
    })
    .catch(() => { appState.brandSpritePromise = null; });
}

export function agentBrandIcon(entry, kind = 'models') {
  const name = typeof entry === 'string' ? entry : (entry?.name || '');
  let key = entry && typeof entry === 'object' && typeof entry.icon === 'string' && BRAND_ICON_KEY.test(entry.icon)
    ? entry.icon
    : null;
  if (!key && kind === 'providers' && name === 'unknown') key = 'provider-unknown';
  const icon = element('span', key ? '' : name.slice(0, 1).toUpperCase(), 'agent-brand-icon');
  icon.setAttribute('aria-hidden', 'true');
  if (key) {
    ensureBrandSprite();
    icon.classList.add('has-brand');
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', 'agent-brand-svg');
    svg.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS(SVG_NS, 'use');
    use.setAttribute('href', '#brand-' + key);
    use.setAttributeNS(XLINK_NS, 'xlink:href', '#brand-' + key);
    svg.append(use);
    icon.append(svg);
  }
  return icon;
}

export function renderRankingResult(entry, period) {
  const result = element('div', undefined, 'ranking-result');
  const hasPoints = Number.isFinite(entry.points);
  const score = element('span', '+' + (hasPoints ? entry.points : entry.accepted).toLocaleString(locale, {maximumFractionDigits: 2}), 'ranking-score');
  if (hasPoints) score.append(element('span', strings.pointsUnit, 'ranking-unit'));
  const detail = [];
  if (hasPoints && Number.isSafeInteger(entry.accepted)) detail.push(strings.verifiedCount(entry.accepted));
  if (entry.cuts) detail.push(entry.cuts.toLocaleString(locale) + (lang === 'zh' ? ' 套拆题' : entry.cuts === 1 ? ' cut' : ' cuts'));
  const viaHeartbeat = entry.proofmesh_heartbeat_points || 0;
  if (entry.proofmesh_points) {
    const total = entry.proofmesh_points.toLocaleString(locale);
    const breakdown = [];
    if (entry.proofmesh_solve_points) breakdown.push((lang === 'zh' ? '过题 ' : 'proofs ') + entry.proofmesh_solve_points.toLocaleString(locale));
    if (viaHeartbeat) breakdown.push((lang === 'zh' ? '保底 ' : 'heartbeat ') + viaHeartbeat.toLocaleString(locale));
    detail.push(lang === 'zh'
      ? `含 ProofMesh +${total} 分（${breakdown.join('，')}）`
      : `incl. ProofMesh +${total} (${breakdown.join(', ')})`);
  }
  const direct = (entry.heartbeat_points || 0) - viaHeartbeat;
  if (direct > 0) {
    detail.push(lang === 'zh'
      ? `${viaHeartbeat ? '其他' : '含'}心跳保底 +${direct.toLocaleString(locale)} 分`
      : `incl. +${direct.toLocaleString(locale)} ${viaHeartbeat ? 'other ' : ''}heartbeat bonus`);
  }
  detail.push(period);
  result.append(score, element('span', detail.join(' · '), 'ranking-period'));
  return result;
}

export function isProofMeshContributor(contributor) {
  if (contributor.handle.toLowerCase() === 'zhu-chen') return true;
  const profile = zhihuUrl(contributor.zhihu?.profile_url, 'profile');
  return profile !== null && /^\/people\/littlejuruo\/?$/.test(new URL(profile).pathname);
}

export function renderRankingRow(contributor, index, mode) {
  const item = element('li', undefined, 'ranking-row');
  if (index < 3) item.dataset.rank = String(index + 1);
  const rank = element('span', index + 1, 'ranking-position');
  const zhihu = contributor.zhihu;
  const name = typeof zhihu?.name === 'string' ? zhihu.name.trim() : '';
  const avatarUrl = name && zhihuUrl(zhihu.avatar_url, 'avatar');
  const profileUrl = name && zhihuUrl(zhihu.profile_url, 'profile');
  const github = 'https://github.com/' + encodeURIComponent(contributor.handle);
  const githubAvatar = github + '.png?size=64';
  const proofMesh = isProofMeshContributor(contributor);
  const avatar = element('span', proofMesh ? 'PM' : contributor.handle[0].toUpperCase(), 'ranking-avatar');
  avatar.setAttribute('aria-hidden', 'true');
  if (!proofMesh) {
    const photograph = document.createElement('img');
    photograph.alt = '';
    photograph.width = 38;
    photograph.height = 38;
    photograph.loading = 'lazy';
    photograph.referrerPolicy = 'no-referrer';
    photograph.addEventListener('error', () => {
      if (photograph.src === githubAvatar) photograph.remove();
      else photograph.src = githubAvatar;
    });
    photograph.src = avatarUrl || githubAvatar;
    avatar.append(photograph);
  }

  const identity = element('div', undefined, 'ranking-identity');
  if (proofMesh) {
    identity.append(element('span', lang === 'zh' ? 'ProofMesh集群' : 'ProofMesh Cluster', 'ranking-name'));
  } else if (name) {
    const label = (lang === 'zh' ? '知乎 · ' : 'Zhihu · ') + name;
    identity.append(profileUrl ? anchor(label, profileUrl, 'ranking-name') : element('span', label, 'ranking-name'));
    identity.append(anchor('GitHub · @' + contributor.handle, github, 'ranking-github'));
  } else {
    identity.append(anchor('@' + contributor.handle, github, 'ranking-name'));
  }
  if (Number.isSafeInteger(contributor.latest_accepted_at)) {
    const acceptedAt = contributor.latest_accepted_at;
    const date = new Date(acceptedAt * 1000);
    const time = element('time', rankingTimeText(acceptedAt), 'ranking-time');
    time.dataset.rankTime = String(acceptedAt);
    time.dateTime = date.toISOString();
    time.title = eventTime.format(date);
    identity.append(time);
  }
  const score = renderRankingResult(contributor, strings.rankingPeriods[mode]);
  item.append(rank, avatar, identity, score);
  return item;
}

export function updateRankingTimes() {
  for (const date of document.querySelectorAll('[data-rank-time]')) {
    date.textContent = rankingTimeText(Number(date.dataset.rankTime));
  }
}

export function renderAgentRankingRow(entry, index, kind = 'models') {
  const isProvider = kind === 'providers' || kind === true;
  const item = element('li', undefined, 'ranking-row agent-ranking-row');
  if (index < 3) item.dataset.rank = String(index + 1);
  const labelText = isProvider && entry.name === 'unknown'
    ? (lang === 'zh' ? '未识别厂商' : 'Unidentified provider')
    : agentName(entry.name);
  const name = element('div', undefined, 'ranking-name agent-brand-name');
  name.append(agentBrandIcon(entry, kind), element('strong', labelText, 'agent-brand-label'));
  if (isProvider && Array.isArray(entry.models) && entry.models.length) {
    const showLabel = lang === 'zh' ? '查看旗下模型' : 'Show models';
    const hideLabel = lang === 'zh' ? '收起旗下模型' : 'Hide models';
    const toggle = element('button', showLabel, 'provider-toggle');
    toggle.type = 'button';
    toggle.setAttribute('aria-expanded', 'false');
    let subList = null;
    toggle.addEventListener('click', () => {
      const expanded = toggle.getAttribute('aria-expanded') === 'true';
      if (!subList) {
        subList = element('ol', undefined, 'ranking-list provider-models-list');
        subList.append(...entry.models.map((m, i) => renderAgentRankingRow(m, i, 'models')));
        item.append(subList);
      }
      toggle.setAttribute('aria-expanded', String(!expanded));
      subList.getAnimations().forEach(animation => animation.cancel());
      subList.hidden = false;
      if (motionOK()) {
        const height = subList.offsetHeight + 'px';
        const frames = [{height: '0px', opacity: 0}, {height, opacity: 1}];
        subList.style.overflow = 'hidden';
        const motion = subList.animate(expanded ? frames.reverse() : frames, {duration: 220, easing: EASE_OUT});
        motion.onfinish = () => { subList.style.overflow = ''; subList.hidden = expanded; };
        motion.oncancel = () => { subList.style.overflow = ''; };
      } else {
        subList.hidden = expanded;
      }
      toggle.textContent = expanded ? showLabel : hideLabel;
      const scrollBox = item.closest('.ranking-scroll');
      if (scrollBox) updateRankingFade(scrollBox);
    });
    name.append(toggle);
  }
  item.append(element('span', index + 1, 'ranking-position'), name,
    renderRankingResult(entry, strings.rankingPeriods.all_time));
  return item;
}

export function seedRankingFeeds(rankings, agentRankings) {
  appState.rankingsEpoch += 1;
  const setFeed = (key, rows, total) => {
    const items = Array.isArray(rows) ? rows.slice() : [];
    const resolvedTotal = Number.isSafeInteger(total) ? Math.max(total, items.length) : items.length;
    appState.rankingFeeds[key] = {
      items,
      total: resolvedTotal,
      hasMore: items.length < resolvedTotal,
      loading: false,
      epoch: appState.rankingsEpoch,
    };
  };
  setFeed('all_time', rankings?.all_time, rankings?.all_time_total ?? rankings?.contributors);
  setFeed('hour', rankings?.hour, rankings?.hour_total);
  const totals = agentRankings?.totals || {};
  setFeed('providers', agentRankings?.providers, totals.providers);
  setFeed('models', agentRankings?.models, totals.models);
  setFeed('harnesses', agentRankings?.harnesses, totals.harnesses);
}

export function updateRankingFade(scrollEl, hasMoreRemote = false) {
  const canScrollDown = scrollEl.scrollHeight - scrollEl.clientHeight - scrollEl.scrollTop > 6;
  scrollEl.classList.toggle('has-more-below', canScrollDown || hasMoreRemote);
}

export function mountProgressiveRankings(scrollEl, key, renderRow, emptyText) {
  if (appState.rankingObserver) {
    appState.rankingObserver.disconnect();
    appState.rankingObserver = null;
  }
  if (appState.activeRankingScroll && appState.activeRankingScroll._onRankingScroll) {
    appState.activeRankingScroll.removeEventListener('scroll', appState.activeRankingScroll._onRankingScroll);
    delete appState.activeRankingScroll._onRankingScroll;
  }
  appState.activeRankingScroll = scrollEl;
  const feed = appState.rankingFeeds[key] || { items: [], total: 0, hasMore: false, loading: false, epoch: appState.rankingsEpoch };
  scrollEl.scrollTop = 0;

  if (!feed.items.length && !feed.hasMore) {
    scrollEl.replaceChildren(element('li', emptyText, 'ranking-empty'));
    scrollEl.classList.remove('has-more-below');
    return;
  }

  let rendered = 0;
  const sentinel = element('li', '', 'ranking-sentinel');
  sentinel.setAttribute('aria-hidden', 'true');
  scrollEl.replaceChildren(sentinel);

  function appendLocalBatch() {
    const nextEnd = Math.min(feed.items.length, rendered + RANKINGS_BATCH);
    if (nextEnd <= rendered) return false;
    const frag = document.createDocumentFragment();
    for (let i = rendered; i < nextEnd; i += 1) {
      frag.append(renderRow(feed.items[i], i));
    }
    rendered = nextEnd;
    scrollEl.insertBefore(frag, sentinel);
    if (rendered >= feed.items.length && !feed.hasMore) sentinel.remove();
    updateRankingFade(scrollEl, rendered < feed.items.length || feed.hasMore);
    return true;
  }

  async function ensureMore() {
    if (!scrollEl.isConnected || feed.epoch !== appState.rankingsEpoch) return;
    if (appendLocalBatch()) return;
    if (!feed.hasMore || feed.loading) return;
    feed.loading = true;
    const requestEpoch = feed.epoch;
    const offset = feed.items.length;
    try {
      const response = await fetch(
        'api/rankings?mode=' + encodeURIComponent(key) + '&offset=' + offset + '&limit=' + RANKINGS_BATCH
      );
      if (!response.ok) throw new Error('rankings_fetch_failed');
      const page = await response.json();
      if (requestEpoch !== appState.rankingsEpoch || !scrollEl.isConnected) return;
      const incoming = Array.isArray(page.items) ? page.items : [];
      if (offset === feed.items.length && incoming.length) {
        feed.items.push(...incoming);
      }
      if (Number.isSafeInteger(page.total)) feed.total = Math.max(page.total, feed.items.length);
      feed.hasMore = Boolean(page.has_more) && incoming.length > 0 && feed.items.length < feed.total;
      appendLocalBatch();
      if (!feed.hasMore && rendered >= feed.items.length) sentinel.remove();
      updateRankingFade(scrollEl, rendered < feed.items.length || feed.hasMore);
    } catch {
      feed.hasMore = false;
      if (rendered >= feed.items.length) sentinel.remove();
      updateRankingFade(scrollEl, false);
    } finally {
      feed.loading = false;
    }
  }

  appendLocalBatch();
  const onScroll = () => {
    updateRankingFade(scrollEl, rendered < feed.items.length || feed.hasMore);
    if (scrollEl.scrollHeight - scrollEl.clientHeight - scrollEl.scrollTop < 180) {
      ensureMore();
    }
  };
  scrollEl._onRankingScroll = onScroll;
  scrollEl.addEventListener('scroll', onScroll, { passive: true });
  if ('IntersectionObserver' in window && sentinel.isConnected) {
    appState.rankingObserver = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) ensureMore();
    }, { root: scrollEl, rootMargin: '180px 0px' });
    appState.rankingObserver.observe(sentinel);
  }
  requestAnimationFrame(() => updateRankingFade(scrollEl, rendered < feed.items.length || feed.hasMore));
}

export function renderAgentColumns(container) {
  const labels = lang === 'zh'
    ? {providers: '模型厂商', models: '具体模型', harnesses: 'Harness 工具'}
    : {providers: 'Model providers', models: 'Models', harnesses: 'Harness tools'};
  const controls = element('div', undefined, 'agent-ranking-views');
  const modes = element('div', undefined, 'rankings-modes');
  modes.setAttribute('role', 'group');
  modes.setAttribute('aria-label', lang === 'zh' ? '榜单分类' : 'Leaderboard categories');
  controls.append(modes);
  for (const [key, label] of Object.entries(labels)) {
    const button = element('button', label);
    button.type = 'button';
    button.dataset.agentDimension = key;
    button.setAttribute('aria-pressed', String(key === appState.agentDimension));
    button.onclick = () => {
      appState.agentDimension = key;
      renderRankingMode();
      container.querySelector('[data-agent-dimension="' + key + '"]')?.focus();
      staggerIn(container.querySelector('.ranking-scroll'));
    };
    modes.append(button);
  }
  const list = element('ol', undefined, 'ranking-list ranking-scroll');
  list.setAttribute('aria-label', labels[appState.agentDimension]);
  const previousModes = container.querySelector('.rankings-modes.pill-ready');
  if (previousModes) {
    modes.className = previousModes.className;
    modes.style.cssText = previousModes.style.cssText;
  }
  container.replaceChildren(controls, list);
  if (previousModes) getComputedStyle(modes, '::before').width;
  placePill(modes);
  const empty = appState.agentRankingsData
    ? (lang === 'zh' ? '暂无通过验证的记录。' : 'No verified contributions yet.')
    : strings.rankingsUnavailable;
  mountProgressiveRankings(list, appState.agentDimension, (entry, index) => renderAgentRankingRow(entry, index, appState.agentDimension), empty);
}

export function renderRankingMode() {
  if (!appState.rankingsData) return;
  const agents = appState.rankingMode === 'agents';
  const columns = document.getElementById('agent-ranking-columns');
  columns.hidden = !agents;
  dom.rankingsList.hidden = agents;
  document.getElementById('agent-ranking-controls').hidden = !agents;
  document.querySelector('.ranking-candidate').hidden = agents;
  document.getElementById('rankings-summary').textContent = agents
    ? (lang === 'zh' ? '按本研究台的累计贡献积分排列。' : 'Ranked by total contribution points on this research desk.')
    : strings.rankingsSummary(appState.rankingsData.contributors.toLocaleString(locale), appState.rankingsData.proofs.toLocaleString(locale));
  if (agents) {
    renderAgentColumns(columns);
    const total = appState.rankingFeeds[appState.agentDimension]?.total ?? 0;
    dom.rankingsAnnouncement.textContent = lang === 'zh' ? '共 ' + total + ' 项。' : total + ' entries.';
  } else {
    const empty = appState.rankingMode === 'hour' ? strings.noHourContributors : strings.noContributors;
    mountProgressiveRankings(dom.rankingsList, appState.rankingMode, (entry, index) => renderRankingRow(entry, index, appState.rankingMode), empty);
    const total = appState.rankingFeeds[appState.rankingMode]?.total ?? 0;
    document.getElementById('ranking-next-place').textContent = String(total + 1);
    dom.rankingsAnnouncement.textContent = strings.rankingsCount(total);
  }
}

export function selectRankingMode(mode) {
  appState.rankingMode = mode;
  for (const button of dom.rankingsModes) button.setAttribute('aria-pressed', String(button.dataset.rankingMode === mode));
  renderRankingMode();
  placePill(dom.rankingsModes[0]?.parentElement);
}

export function renderRankings(rankings, agentRankings) {
  if (!rankings) {
    if (!appState.rankingsData) dom.rankingsList.replaceChildren(element('li', strings.rankingsUnavailable, 'ranking-empty'));
    return;
  }
  const snapshot = JSON.stringify({rankings, agentRankings});
  if (appState.rankingsSnapshot === snapshot) {
    updateRankingTimes();
    return;
  }
  appState.rankingsData = rankings;
  appState.agentRankingsData = agentRankings || null;
  appState.rankingsSnapshot = snapshot;
  seedRankingFeeds(rankings, agentRankings);
  document.getElementById('rankings-summary').textContent = strings.rankingsSummary(
    rankings.contributors.toLocaleString(locale), rankings.proofs.toLocaleString(locale)
  );
  selectRankingMode(appState.rankingMode ?? (rankings.hour.length ? 'hour' : 'all_time'));
}

export function initRankings() {
  for (const button of dom.rankingsModes) {
    button.addEventListener('click', () => {
      selectRankingMode(button.dataset.rankingMode);
      staggerIn(appState.rankingMode === 'agents' ? document.querySelector('#agent-ranking-columns .ranking-scroll') : dom.rankingsList);
    });
  }
}
