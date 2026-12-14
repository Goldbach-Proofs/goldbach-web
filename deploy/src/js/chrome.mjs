/*
 * 【模块职责】页面外壳交互、公告弹窗、提示词复制、滚动定位与埋点（chrome.mjs）
 * 【设计意图】把导航栏、阶段新闻弹窗、参与指南锚点、Sticky Masthead 高度同步、目录 Section Spy、
 *            快捷键（`/` 搜索、`Esc` 关闭）与点击统计全部收拢为独立壳层模块，避免污染业务状态。
 * 【核心实现】导出 `initNavMenu`、`initStageDialogs`、`initPromptControls`、`initAvatarFallbacks`、
 *            `initDesktopChrome` 与同步读取 `document.currentScript` 的 `initClickTracker`。
 */

import { lang, topic } from './config.mjs';
import { bindPromptCopy, setTrackEndpoint, trackAnalytics, trackEvent } from './dom.mjs';
import { motionOK, placePill } from './motion.mjs';
import { appState, dom } from './state.mjs';

export function initNavMenu() {
  if (!dom.menu || !dom.navigation) return;
  dom.menu.addEventListener('click', () => {
    dom.menu.setAttribute('aria-expanded', String(dom.navigation.classList.toggle('expanded')));
  });
  dom.navigation.addEventListener('click', () => {
    dom.navigation.classList.remove('expanded');
    dom.menu.setAttribute('aria-expanded', 'false');
  });
}

export function initStageDialogs() {
  const stageNews = document.getElementById('stage-news-dialog');
  if (!topic && stageNews && typeof stageNews.showModal === 'function') {
    const seenKey = 'goldbach.stage-news.zhihu-2115910517739082842';
    let seen = false;
    try { seen = localStorage.getItem(seenKey) === '1'; } catch {}
    stageNews.addEventListener('close', () => {
      try { localStorage.setItem(seenKey, '1'); } catch {}
    });
    stageNews.querySelector('a[href="#stage-results-news"]')?.addEventListener('click', () => {
      stageNews.close();
      document.getElementById('stage-results-news')?.focus({preventScroll: true});
    });
    stageNews.querySelector('[data-news-video], [data-news-link]')?.addEventListener('click', () => stageNews.close());
    const hasDeepLink = location.hash || new URLSearchParams(location.search).has('lemma');
    if (!seen && !hasDeepLink) stageNews.showModal();
  }

  const researchNews = document.getElementById('lpf-news');
  if (researchNews && typeof researchNews.showModal === 'function') {
    const opener = document.getElementById('lpf-news-open');
    const seenKey = 'quadratic-primes.news.coe-2026-s41cw';
    opener.addEventListener('click', event => {
      event.preventDefault();
      researchNews.showModal();
    });
    researchNews.addEventListener('close', () => {
      try { localStorage.setItem(seenKey, '1'); } catch {}
      opener.focus({preventScroll: true});
    });
    let seen = false;
    try { seen = localStorage.getItem(seenKey) === '1'; } catch {}
    if (!seen) researchNews.showModal();
  }
}

export function initPromptControls() {
  const agentPrompt = document.getElementById('agent-prompt');
  if (!agentPrompt) return;

  bindPromptCopy(
    document.getElementById('copy-prompt'),
    agentPrompt,
    document.getElementById('copy-announcement'),
    undefined,
    'copy-home-prompt'
  );

  bindPromptCopy(
    document.getElementById('copy-proofmesh-prompt'),
    document.getElementById('proofmesh-prompt'),
    document.getElementById('proofmesh-copy-announcement')
  );

  const rankingsPrompt = document.getElementById('rankings-prompt');
  if (rankingsPrompt) {
    rankingsPrompt.textContent = agentPrompt.textContent;
    bindPromptCopy(
      document.getElementById('copy-rankings'),
      rankingsPrompt,
      document.getElementById('rankings-copy-announcement'),
      undefined,
      'copy-home-prompt'
    );
  }

  const participation = document.getElementById('participation');
  if (participation) {
    const prompt = document.getElementById('participation-prompt');
    prompt.textContent = agentPrompt.textContent;
    bindPromptCopy(
      document.getElementById('copy-participation-prompt'),
      prompt,
      document.getElementById('participation-copy-announcement'),
      undefined,
      'copy-home-prompt'
    );
    bindPromptCopy(
      document.getElementById('copy-github-auth'),
      document.getElementById('github-auth-command'),
      document.getElementById('github-auth-announcement'),
      '请复制已选中的命令。'
    );

    const source = new URLSearchParams(window.location.search).get('from');
    const referrerHost = document.referrer ? new URL(document.referrer).hostname : '';
    if (source === 'zhihu' || referrerHost === 'zhihu.com' || referrerHost.endsWith('.zhihu.com')) {
      participation.open = true;
    }
    const openParticipationAnchor = () => {
      if (window.location.hash === '#participation') {
        participation.open = true;
        participation.scrollIntoView({behavior: motionOK() ? 'smooth' : 'auto', block: 'nearest'});
        const summary = participation.querySelector('summary');
        summary?.classList.remove('is-landed');
        void summary?.offsetWidth;
        summary?.classList.add('is-landed');
      }
    };
    openParticipationAnchor();
    window.addEventListener('hashchange', openParticipationAnchor);
  }
}

export function initAvatarFallbacks() {
  for (const img of document.querySelectorAll('.author-avatar img')) {
    img.addEventListener('error', () => img.remove());
  }
}

// Orientation and hand feel: sticky masthead state, section spy, back-to-top, segment pills, dialogs, keys.
export function initDesktopChrome() {
  const masthead = document.querySelector('.masthead');
  const rootStyle = document.documentElement.style;
  if (masthead) {
    const syncHeight = () => rootStyle.setProperty('--masthead-h', masthead.offsetHeight + 'px');
    syncHeight();
    if (typeof ResizeObserver === 'function') new ResizeObserver(syncHeight).observe(masthead);
  }
  const groups = () => document.querySelectorAll('.rankings-modes, .research-map-v4 .rm-segments');
  const placeAll = () => groups().forEach(placePill);
  document.addEventListener('click', event => {
    const group = event.target.closest?.('.rankings-modes, .rm-segments');
    if (group) requestAnimationFrame(() => placePill(group));
  });
  let resizeTimer = 0;
  window.addEventListener('resize', () => {
    window.clearTimeout(resizeTimer);
    resizeTimer = window.setTimeout(placeAll, 120);
  });
  placeAll();
  document.fonts?.ready.then(placeAll);

  for (const dialog of document.querySelectorAll('dialog')) {
    dialog.addEventListener('click', event => {
      if (event.target !== dialog || !event.detail) return;
      const box = dialog.getBoundingClientRect();
      if (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom) dialog.close();
    });
  }

  document.addEventListener('keydown', event => {
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
    const typing = event.target.closest?.('input, textarea, select, [contenteditable]');
    if (event.key === '/' && !typing) {
      const search = document.getElementById('rm-search');
      if (!search || !search.offsetParent) return;
      event.preventDefault();
      search.focus({preventScroll: true});
      search.scrollIntoView({block: 'center', behavior: motionOK() ? 'smooth' : 'auto'});
    } else if (event.key === 'Escape') {
      if (dom.navigation?.classList.contains('expanded')) {
        dom.navigation.classList.remove('expanded');
        dom.menu?.setAttribute('aria-expanded', 'false');
        dom.menu?.focus();
      } else if (!typing && !document.querySelector('dialog[open]')) {
        appState.researchMap?.clearFocus();
      }
    }
  });

  if (typeof IntersectionObserver !== 'function') return;
  const marker = height => {
    const node = document.createElement('div');
    node.setAttribute('aria-hidden', 'true');
    node.style.cssText = 'position:absolute;top:0;left:0;width:1px;pointer-events:none;height:' + height;
    document.body.append(node);
    return node;
  };
  if (masthead) {
    new IntersectionObserver(([entry]) => masthead.classList.toggle('is-scrolled', !entry.isIntersecting)).observe(marker('8px'));
  }
  const toTop = document.querySelector('.to-top');
  if (toTop) {
    let farDown = false;
    let nearEnd = false;
    const sync = () => toTop.classList.toggle('is-visible', farDown && !nearEnd);
    new IntersectionObserver(([entry]) => {
      farDown = !entry.isIntersecting;
      sync();
    }).observe(marker('150vh'));
    const walls = document.querySelectorAll('.sponsor-wall');
    const end = walls[walls.length - 1] || document.querySelector('.footer');
    if (end) {
      new IntersectionObserver(([entry]) => {
        nearEnd = entry.isIntersecting && window.innerWidth <= 640;
        sync();
      }).observe(end);
    }
  }

  const spied = [...document.querySelectorAll('#site-nav a[href^="#"]')]
    .map(link => {
      const ids = [decodeURIComponent(link.hash.slice(1)), ...(link.dataset.spyExtra || '').split(/\s+/).filter(Boolean)];
      const sections = ids.map(id => document.getElementById(id)).filter(s => s && s.closest('main'));
      return [link, sections];
    })
    .filter(([, sections]) => sections.length);
  if (!spied.length) return;
  const inBand = new Set();
  const spy = new IntersectionObserver(entries => {
    for (const entry of entries) entry.isIntersecting ? inBand.add(entry.target) : inBand.delete(entry.target);
    let current = spied.find(([, sections]) => sections.some(s => inBand.has(s) && location.hash === '#' + s.id))
      || spied.find(([, sections]) => sections.some(s => inBand.has(s)));
    if (!current) {
      const firstTop = Math.min(...spied.flatMap(([, sections]) => sections.map(s => s.getBoundingClientRect().top)));
      if (firstTop <= window.innerHeight * .4) return;
    }
    for (const [link] of spied) {
      if (current && link === current[0]) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    }
  }, {rootMargin: '-38% 0px -58% 0px'});
  for (const [, sections] of spied) {
    for (const section of sections) spy.observe(section);
  }
}

// Every link that hands a visitor to Zhihu is counted, with its destination as the breakdown key.
function zhihuDestination(href) {
  if (typeof href !== 'string' || !href) return null;
  let url;
  try { url = new URL(href, document.baseURI); } catch { return null; }
  const host = url.hostname.toLowerCase();
  if ((url.protocol === 'https:' || url.protocol === 'http:') && (host === 'zhihu.com' || host.endsWith('.zhihu.com'))) {
    const target = (host.replace(/^www\./, '') + encodeURI(url.pathname)).replace(/\/+$/, '');
    return target.length > 400 ? target.slice(0, 400) : target;
  }
  // Same-origin sign-in entry points redirect to Zhihu's OAuth page.
  try {
    if (url.origin === new URL(document.baseURI).origin && /(^|\/)auth\/zhihu(\/community)?$/.test(url.pathname)) return 'auth/zhihu';
  } catch { return null; }
  return null;
}

export function initClickTracker() {
  const script = document.currentScript;
  const siteScript = script?.dataset?.siteScript || script?.src;
  if (siteScript) setTrackEndpoint(new URL('api/track', new URL(siteScript, document.baseURI)));
  document.addEventListener('click', event => {
    if (event.button === 0) outbound(event);
    const shareBtn = event.target.closest?.('#share-card-download, [data-share-export]');
    if (shareBtn) {
      trackEvent('share-card-export');
      return;
    }
    const link = event.target.closest?.('a');
    if (!link) return;
    const explicit = link.dataset.clickTrack;
    if (explicit) trackEvent(explicit);
    const destination = zhihuDestination(link.href);
    if (destination) {
      trackEvent('zhihu-outbound', destination);
      return;
    }
    if (explicit) return;
    if (typeof link.href === 'string' && link.href.startsWith('https://github.com/CGandGameEngineLearner/goldbach-proofs')) {
      trackEvent('github-outbound');
    }
  }, true);
  function outbound(event) {
    const link = event.target.closest?.('a[href]');
    if (!link) return;
    const { partnerId, placementId, destinationId } = link.dataset;
    if (partnerId && placementId && destinationId) {
      trackAnalytics('outbound_click', partnerId, placementId, destinationId);
    } else {
      const url = new URL(link.href, window.location?.href || document.baseURI);
      if (['http:', 'https:'].includes(url.protocol) &&
          (url.hostname === 'zhihu.com' || url.hostname.endsWith('.zhihu.com'))) {
        trackAnalytics('outbound_click', 'zhihu', 'untagged', 'zhihu_other');
      }
    }
  }
  document.addEventListener('auxclick', event => { if (event.button === 1) outbound(event); }, true);
  document.addEventListener('toggle', event => {
    const details = event.target;
    if (details?.tagName === 'DETAILS' && details.open && details.querySelector?.('.qr-grid, .discussion-qr, .qr-tile')) {
      trackEvent('community-qr-open');
    }
  }, true);
  let jsErrorsSent = 0;
  const reportJsError = () => {
    if (jsErrorsSent >= 3) return;
    jsErrorsSent += 1;
    trackEvent('js-error');
  };
  window.addEventListener('error', reportJsError);
  window.addEventListener('unhandledrejection', reportJsError);
}
