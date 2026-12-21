const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const siteSource = fs.readFileSync(path.join(__dirname, '../../deploy/site.js'), 'utf8');

function makeNode(tag, id = '') {
  const listeners = new Map();
  const classes = new Set();
  const children = [];
  let _innerHTML = '';
  const node = {
    tagName: tag.toUpperCase(),
    id,
    hidden: false,
    open: false,
    disabled: false,
    value: '',
    textContent: '',
    dataset: {},
    style: {},
    attributes: {},
    clientWidth: 120,
    offsetHeight: 200,
    children,
    childNodes: children,
    classList: {
      add: (...c) => c.forEach(x => classes.add(x)),
      remove: (...c) => c.forEach(x => classes.delete(x)),
      toggle: (c, force) => (force === undefined ? (classes.has(c) ? (classes.delete(c), false) : (classes.add(c), true)) : (force ? (classes.add(c), true) : (classes.delete(c), false))),
      contains: c => classes.has(c),
    },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k]; },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatch(type, event = {}) {
      for (const fn of listeners.get(type) || []) fn({ target: node, preventDefault() {}, ...event });
    },
    append(...items) { children.push(...items); },
    replaceChildren(...items) { children.length = 0; children.push(...items); },
    cloneNode() { return makeNode(tag, id); },
    closest(sel) { return sel === 'details' ? node._details || null : null; },
    getBoundingClientRect() { return { left: 0, top: 0, right: 100, bottom: 50, width: 100, height: 50 }; },
    scrollIntoView() {},
    focus() {},
    setSelectionRange() {},
    hasChildNodes() { return children.length > 0; },
    querySelector(sel) { return node._slots?.[sel] || null; },
    querySelectorAll() { return []; },
    get innerHTML() { return _innerHTML; },
    set innerHTML(val) { _innerHTML = String(val); },
    get outerHTML() {
      const inner = _innerHTML || (children.length ? children.map(c => (typeof c === 'string' ? c : c.outerHTML)).join('') : this.textContent);
      return `<${tag}>${inner}</${tag}>`;
    },
  };
  return node;
}

function buildHarness(fetchImpl) {
  const detailsNode = makeNode('details');
  const lemmaSearch = makeNode('input', 'lemma-search');
  lemmaSearch._details = detailsNode;

  const mapOverview = makeNode('div', 'map-overview');
  const mapRouteView = makeNode('div', 'map-route-view');
  const mapFocusbar = makeNode('div', 'map-focusbar');
  const rmBoard = makeNode('div', 'rm-board');
  const rmLevels = makeNode('div', 'rm-levels');
  const rmBoardSvg = makeNode('svg', 'rm-board-svg');
  const rmGoal = makeNode('div', 'rm-goal');
  const rmState = makeNode('select', 'rm-state');
  const rmSearchResults = makeNode('div', 'rm-search-results');

  const root = makeNode('div', 'research-map-v4');
  root._slots = {
    '#map-overview': mapOverview,
    '#map-route-view': mapRouteView,
    '#map-focusbar': mapFocusbar,
    '#rm-board': rmBoard,
    '#rm-levels': rmLevels,
    '#rm-board-svg': rmBoardSvg,
    '#rm-goal': rmGoal,
    '#rm-state': rmState,
    '#rm-search-results': rmSearchResults,
  };

  const elementsById = new Map([
    ['research-map-v4', root],
    ['page-title', Object.assign(makeNode('h1', 'page-title'), { textContent: 'Goldbach' })],
    ['lemma-search', lemmaSearch],
    ['lemma-state', makeNode('select', 'lemma-state')],
    ['lemma-rows', makeNode('tbody', 'lemma-rows')],
    ['page-range', makeNode('span', 'page-range')],
    ['previous-page', makeNode('button', 'previous-page')],
    ['next-page', makeNode('button', 'next-page')],
    ['page-select', Object.assign(makeNode('select', 'page-select'), { options: [] })],
    ['map-context', makeNode('span', 'map-context')],
    ['map-reset', makeNode('button', 'map-reset')],
    ['lemma-dialog', makeNode('dialog', 'lemma-dialog')],
    ['detail-content', makeNode('div', 'detail-content')],
    ['lemma-detail', Object.assign(makeNode('dialog', 'lemma-detail'), { showModal() { this.open = true; } })],
    ['lemma-detail-content', makeNode('div', 'lemma-detail-content')],
    ['rankings-list', makeNode('ol', 'rankings-list')],
    ['rankings-announcement', makeNode('span', 'rankings-announcement')],
    ['activity-list', makeNode('ol', 'activity-list')],
    ['activity-range', makeNode('span', 'activity-range')],
    ['activity-previous', makeNode('button', 'activity-previous')],
    ['activity-next', makeNode('button', 'activity-next')],
    ['activity-page-input', makeNode('input', 'activity-page-input')],
    ['activity-page-total', makeNode('span', 'activity-page-total')],
    ['record-list', makeNode('ol', 'record-list')],
    ['record-range', makeNode('span', 'record-range')],
    ['record-previous', makeNode('button', 'record-previous')],
    ['record-next', makeNode('button', 'record-next')],
    ['record-page-input', makeNode('input', 'record-page-input')],
    ['record-page-total', makeNode('span', 'record-page-total')],
  ]);

  const timers = [];
  const docListeners = new Map();
  const winListeners = new Map();
  const locationObj = { hash: '', search: '', pathname: '/' };

  const documentMock = {
    documentElement: { lang: 'en', style: { setProperty() {} } },
    body: { dataset: {}, append() {}, prepend() {} },
    baseURI: 'https://www.goldbach.tech/',
    currentScript: { src: 'https://www.goldbach.tech/site.js' },
    hidden: false,
    activeElement: null,
    getElementById: id => elementsById.get(id) || null,
    createElement: tag => makeNode(tag),
    createElementNS: (_, tag) => makeNode(tag),
    createDocumentFragment: () => makeNode('frag'),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
  };

  const windowMock = {
    innerWidth: 1440,
    scrollY: 0,
    location: locationObj,
    scrollTo() {},
    matchMedia: () => ({ matches: true }),
    setTimeout(fn) { timers.push(fn); return timers.length; },
    clearTimeout() {},
    setInterval() { return 1; },
    clearInterval() {},
    requestAnimationFrame(fn) { fn(); return 1; },
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
  };

  // Expose createResearchMap and appState from the bundled site.js IIFE for verification.
  const instrumented = siteSource.replace(
    /if\s*\(typeof document !== 'undefined'\)\s*\{\s*bootstrap\(\);\s*\}\s*\}\)\(\);/,
    'globalThis.__TEST_EXPORTS__ = { createResearchMap, appState, dom, initDomRefs }; })();'
  );
  assert.notEqual(instrumented, siteSource, 'Expected bootstrap() guard in site.js');

  const context = {
    window: windowMock,
    document: documentMock,
    location: locationObj,
    localStorage: { getItem: () => null, setItem() {} },
    navigator: { clipboard: { writeText: async () => {} } },
    CSS: { escape: s => s },
    URL,
    URLSearchParams,
    Intl,
    AbortController,
    AbortSignal,
    Date,
    Map,
    Set,
    Array,
    Object,
    Number,
    String,
    Boolean,
    Math,
    JSON,
    Promise,
    Error,
    RegExp,
    fetch: fetchImpl,
    setTimeout: windowMock.setTimeout,
    clearTimeout: windowMock.clearTimeout,
    setInterval: windowMock.setInterval,
    clearInterval: windowMock.clearInterval,
    requestAnimationFrame: windowMock.requestAnimationFrame,
  };
  context.globalThis = context;
  vm.runInNewContext(instrumented, context);
  context.__TEST_EXPORTS__.initDomRefs();
  return { ...context.__TEST_EXPORTS__, root, mapRouteView, rmSearchResults, detailsNode, timers, locationObj, winListeners };
}

test('bundled site.js research-map enters track, paginates >24 search, and handles empty routes without ReferenceError', async () => {
  const sampleGaps = Array.from({ length: 14 }, (_, i) => ({
    id: `L-goldbach-core-${i + 1}`,
    role: i === 0 ? 'target' : 'lemma',
    proved: i > 10,
    challenge_only: i === 0,
    plain_statement: { zh: `核心引理 ${i + 1}`, en: `Core lemma ${i + 1}` },
    depends_on: [],
    reported_users: i === 0 ? 2 : 0,
  }));

  const searchGaps = Array.from({ length: 24 }, (_, i) => ({
    id: `L-goldbach-search-${i + 1}`,
    plain_statement: { zh: `搜索 ${i + 1}`, en: `Search ${i + 1}` },
  }));

  const fetchMock = async (url) => {
    const href = String(url);
    if (href.includes('route=__core')) {
      return {
        ok: true,
        json: async () => ({ page: 1, total: 14, has_edges: false, gaps: sampleGaps }),
      };
    }
    if (href.includes('q=prime')) {
      return {
        ok: true,
        json: async () => ({ page: 1, total: 25, has_edges: false, gaps: searchGaps }),
      };
    }
    return { ok: true, json: async () => ({ page: 1, total: 0, gaps: [] }) };
  };

  const env = buildHarness(fetchMock);
  env.dom.programs = new Map([['foundation', Object.assign(makeNode('button'), {
    querySelector: () => Object.assign(makeNode('span'), { textContent: 'Foundations' }),
  })]]);

  const map = env.createResearchMap();
  // 1. Empty tracks fallback (previously threw ReferenceError: programs is not defined).
  map.update([], { '__core': { foundation: { total: 14, open: 11, open_target: 1, verified: 3, available: 10, target: 1, progress: 0 } } }, 14);

  // 2. Enter __core track with 14 real lemmas via hashchange (previously threw ReferenceError: pageSize is not defined).
  map.update(
    [{ id: 't1', title: { zh: '路线 1', en: 'Track 1' }, description: { zh: '说明', en: 'Desc' }, feeds: [] }],
    {
      't1': { foundation: { total: 5, open: 5, open_target: 1, verified: 0, available: 4, target: 1, progress: 0 } },
      '__core': { foundation: { total: 14, open: 11, open_target: 1, verified: 3, available: 10, target: 1, progress: 0 } },
    },
    19
  );
  env.locationObj.hash = '#route=__core';
  for (const fn of env.winListeners.get('hashchange') || []) fn();
  // Let async refreshTrack settle.
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.match(env.mapRouteView.innerHTML, /L-goldbach-core-1/);
  assert.match(env.mapRouteView.innerHTML, /L-goldbach-core-14/);
  assert.match(env.mapRouteView.innerHTML, /2 working/);
  assert.match(env.mapRouteView.innerHTML, /challenge-only-chip/);

  // 2b. Clicking a data-open-gap button inside the expanded inline detail opens the lemma detail dialog.
  const openBtn = makeNode('button');
  openBtn.dataset.openGap = 'L-goldbach-core-1';
  openBtn.closest = () => openBtn;
  env.root.dispatch('click', { target: openBtn });
  assert.equal(env.appState.selectedGap, 'L-goldbach-core-1');
  assert.equal(env.dom.lemmaDialog.open, true);

  // 3. Global search returning 25 total (>24 shown) renders "See all matches" without ReferenceError: lemmaDisclosure is not defined.
  env.root.dispatch('input', { target: { id: 'rm-search', value: 'prime' } });
  while (env.timers.length) {
    const fn = env.timers.shift();
    await fn();
  }
  await new Promise(r => setImmediate(r));
  const seeAll = env.rmSearchResults.children.find(c => c.textContent === 'See all matches');
  assert.ok(seeAll, 'Expected See all matches button when total > gaps.length');
});
