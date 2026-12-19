import assert from 'node:assert/strict';
import test from 'node:test';

import { webcrypto } from 'node:crypto';
import fs from 'node:fs';
import vm from 'node:vm';
import { lang, strings } from '../../deploy/src/js/config.mjs';
import { initClickTracker } from '../../deploy/src/js/chrome.mjs';
import { agentName, bindPromptCopy, closedClaimLabel, rankingTimeText, reportLabel, taskHref, zhihuUrl } from '../../deploy/src/js/dom.mjs';
import { initDonations } from '../../deploy/src/js/donations.mjs';
import {
  hasLatex, plainTextOf, renderMathIn, resolveLatexAssetUrls,
  tokenizeBareMath, tokenizeLatex, tokenizeTextWithMath, tokenizeWholeFormula, unicodeMathToLatex,
} from '../../deploy/src/js/latex.mjs';
import { ensureBrandSprite, isProofMeshContributor, seedRankingFeeds } from '../../deploy/src/js/rankings.mjs';
import { activityTotalPages, proofCertificateHref } from '../../deploy/src/js/records.mjs';

test('certificate links are confined to the current desk and eligible records', () => {
  const run = {run_id: 123, run_attempt: 2, certificate: true};
  assert.equal(proofCertificateHref(run), 'certificate?run=123&attempt=2&lang=en');
  assert.equal(proofCertificateHref({...run, certificate: false}), null);
});
import { createResearchMap } from '../../deploy/src/js/research-map.mjs';
import { appState, dom } from '../../deploy/src/js/state.mjs';
import { assigned, canClaim, canHardFlag, challengeOnlySummary, gapStatus, hardFlagSummary, programOf, rememberTasks } from '../../deploy/src/js/tasks.mjs';

function analyticsHarness(t) {
  const listeners = new Map();
  const requests = [];
  const globals = {
    document: { baseURI: 'https://example.test/problems/topic/', currentScript: { src: 'https://example.test/site.js' },
      addEventListener: (type, handler) => listeners.set(type, handler) },
    window: { addEventListener() {}, clearTimeout() {}, setTimeout() {},
      getSelection: () => ({ removeAllRanges() {}, addRange() {} }) },
    crypto: webcrypto,
    fetch: (url, options) => {
      requests.push({ path: new URL(url).pathname, ...options, body: JSON.parse(options.body) });
      return Promise.reject(new Error('offline'));
    },
  };
  for (const [key, value] of Object.entries(globals)) {
    const descriptor = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { configurable: true, value });
    t.after(() => descriptor ? Object.defineProperty(globalThis, key, descriptor) : delete globalThis[key]);
  }
  initClickTracker();
  return { listeners, requests };
}

function analyticsPayloads(requests) {
  const ids = new Set();
  return requests.filter(({ path }) => path === '/api/analytics/v2').map(request => {
    assert.equal(request.method, 'POST');
    assert.equal(request.keepalive, true);
    assert.equal(request.headers['Content-Type'], 'application/json');
    const { client_event_id, ...payload } = request.body;
    assert.match(client_event_id, /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/);
    assert.equal(ids.has(client_event_id), false);
    ids.add(client_event_id);
    return payload;
  });
}

test('delegated analytics handles tagged links and Zhihu fallback without blocking navigation', t => {
  const { listeners, requests } = analyticsHarness(t);
  const fire = (type, button, href, dataset = {}) => listeners.get(type)?.({ button,
    target: { closest: selector => ['a', 'a[href]'].includes(selector) ? { href, dataset } : null },
    preventDefault: () => assert.fail('Tracking must never block navigation'),
  });
  fire('click', 0, 'https://www.zhihu.com/question/2108591052059665116', {
    partnerId: 'zhihu', placementId: 'hero_discussion', destinationId: 'q2108591052059665116', clickTrack: 'zhihu-question',
  });
  fire('auxclick', 1, 'https://zhuanlan.zhihu.com/p/123?private=value');
  fire('auxclick', 2, 'https://www.zhihu.com/');
  fire('click', 0, 'https://zhihu.com.example.test/');
  fire('click', 0, 'https://notzhihu.com/');
  assert.deepEqual(analyticsPayloads(requests), [
    { event_type: 'outbound_click', partner_id: 'zhihu', placement_id: 'hero_discussion', destination_id: 'q2108591052059665116' },
    { event_type: 'outbound_click', partner_id: 'zhihu', placement_id: 'untagged', destination_id: 'zhihu_other' },
  ]);
  assert.deepEqual(requests.filter(({ path }) => path === '/api/track').map(({ body }) => body), [
    { key: 'zhihu-question' },
    { key: 'zhihu-outbound', target: 'zhihu.com/question/2108591052059665116' },
  ]);
});

test('prompt copy reports only a successful clipboard write and preserves manual selection on failure', async t => {
  const { requests } = analyticsHarness(t);
  const navigatorDescriptor = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  const clipboard = { writeText: async () => { throw new Error('denied'); } };
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { clipboard } });
  t.after(() => navigatorDescriptor ? Object.defineProperty(globalThis, 'navigator', navigatorDescriptor) : delete globalThis.navigator);
  const disclosure = { open: false };
  const prompt = { textContent: 'not for telemetry', closest: () => disclosure };
  document.createRange = () => ({ selectNodeContents: value => assert.equal(value, prompt) });
  let copy;
  const button = { childNodes: [], dataset: {}, style: {}, getBoundingClientRect: () => ({ width: 50 }),
    addEventListener: (_, handler) => { copy = handler; } };
  const announcement = {};
  bindPromptCopy(button, prompt, announcement, 'manual', 'copy-home-prompt');
  await copy();
  assert.equal(disclosure.open, true);
  assert.equal(announcement.textContent, 'manual');
  assert.deepEqual(requests, []);
  clipboard.writeText = async text => assert.equal(text, prompt.textContent);
  await copy();
  assert.equal(announcement.textContent, strings.copied);
  assert.deepEqual(analyticsPayloads(requests), [
    { event_type: 'clipboard_success', partner_id: 'goldbach', placement_id: 'copy', destination_id: 'clipboard' },
  ]);
  assert.deepEqual(requests.filter(({ path }) => path === '/api/track').map(({ body }) => body), [{ key: 'copy-home-prompt' }]);
});

test('config and dom pure helpers work without a browser DOM', () => {
  assert.equal(lang, 'en');
  assert.equal(closedClaimLabel(), 'Closed to new claims');
  assert.equal(closedClaimLabel({ claims_closed_reason: 'superseded_by_parent' }), 'Superseded by settled target');
  assert.equal(closedClaimLabel({ claims_closed_reason: 'cut_inactive' }), 'Inactive cut premise');
  assert.equal(taskHref('L-goldbach-1', 'goldbach'), '?lang=en&lemma=L-goldbach-1');
  assert.equal(taskHref('L-twin-primes-1', 'twin-primes'), 'problems/twin-primes/?lang=en&lemma=L-twin-primes-1');
  assert.equal(reportLabel({ reported_users: 0 }), '');
  assert.equal(reportLabel({ reported_users: 3 }), '3 working');
  assert.equal(agentName('claude-code'), 'Claude Code');
  assert.equal(agentName('antigravity'), 'Google Antigravity');
  assert.equal(agentName('unknown'), 'Unknown / unrecorded');
  assert.equal(agentName('other'), 'Other tools');
  assert.equal(agentName('custom-model'), 'custom-model');

  assert.equal(zhihuUrl('https://www.zhihu.com/people/alice', 'profile'), 'https://www.zhihu.com/people/alice');
  assert.equal(zhihuUrl('https://evil.example/people/alice', 'profile'), null);
  assert.equal(zhihuUrl('http://www.zhihu.com/people/alice', 'profile'), null);
  assert.equal(zhihuUrl('https://pic1.zhimg.com/v2-abc.jpg', 'avatar'), 'https://pic1.zhimg.com/v2-abc.jpg');
  assert.equal(zhihuUrl('https://pic1.zhimg.com:8443/v2-abc.jpg', 'avatar'), null);

  const nowSec = Math.floor(Date.now() / 1000);
  assert.equal(rankingTimeText(nowSec - 10), strings.justNow);
});

test('tasks state transitions and eligibility rules operate cleanly on appState', () => {
  appState.gapRoutes.clear();
  for (const k of Object.keys(appState.assignments)) delete appState.assignments[k];
  dom.programs = new Map([['circle', {}]]);

  rememberTasks([
    { id: 'L-goldbach-open', route_id: 'circle', proved: false },
    { id: 'L-goldbach-working', track: 'circle', proved: false, assignment: 'working' },
    { id: 'L-goldbach-done', track: 'other', proved: true },
  ]);

  assert.equal(programOf({ route_id: 'circle' }), 'circle');
  assert.equal(programOf({ track: 'sieve' }), 'sieve');
  assert.equal(assigned({ id: 'L-goldbach-working', proved: false }), true);
  assert.equal(assigned({ id: 'L-goldbach-working', proved: true }), false);

  assert.equal(gapStatus({ id: 'L-goldbach-open', proved: false }).kind, 'available');
  assert.equal(gapStatus({ id: 'L-goldbach-working', proved: false }).kind, 'occupied');
  assert.equal(gapStatus({ id: 'L-goldbach-done', proved: true }).kind, 'verified');
  assert.equal(gapStatus({ id: 'L-goldbach-closed', proved: false, claims_closed: true }).kind, 'closed');
  assert.equal(
    gapStatus({ id: 'L-goldbach-sup', proved: false, claims_closed: true, claims_closed_reason: 'superseded_by_parent' }).label,
    'Superseded by settled target'
  );

  assert.equal(canClaim({ id: 'L-goldbach-open', proved: false }), true);
  assert.equal(canClaim({ id: 'L-goldbach-working', proved: false }), false);
  assert.equal(canClaim({ id: 'L-goldbach-working', proved: false, parallel: true }), true);
  assert.equal(canClaim({ id: 'L-goldbach-done', proved: true }), false);
  assert.equal(canClaim({ id: 'L-goldbach-closed', proved: false, claims_closed: true }), false);
  const futureCutoff = Math.floor(Date.now() / 1000) + 3600;
  assert.equal(canClaim({ id: 'L-goldbach-pool', proved: true, reward_pool: { closes_at: futureCutoff } }), true);
  assert.equal(canClaim({ id: 'L-goldbach-pool-ended', proved: true, reward_pool: { closes_at: 100 } }), false);

  assert.equal(canHardFlag({ id: 'L-goldbach-open', proved: false }), true);
  assert.equal(canHardFlag({ id: 'L-goldbach-done', proved: true }), false);
  assert.equal(canHardFlag({ id: 'L-goldbach-flagged', proved: false, hard_flag: { status: 'pending_review', pending_review: true, reason_short: 'Needs GRH', flagged_by: 'alice', model: 'gpt-5' } }), false);

  const pendingHf = hardFlagSummary({
    hard_flag: {
      status: 'pending_review',
      pending_review: true,
      reason_short: 'Needs open GRH',
      flagged_by: 'alice',
      model: 'claude-opus-4-6',
    },
  });
  assert.equal(pendingHf.pending, true);
  assert.equal(pendingHf.badge, 'Ultra-Hard');
  assert.equal(pendingHf.pendingBadge, 'Pending Review');
  assert.equal(pendingHf.metaText, 'Needs open GRH · @alice · claude-opus-4-6');

  const approvedHf = hardFlagSummary({
    hard_flag: {
      status: 'approved',
      pending_review: false,
      reason_short: 'Parity barrier',
      flagged_by: 'bob',
      model: 'human',
    },
  });
  assert.equal(approvedHf.pending, false);
  assert.equal(approvedHf.pendingBadge, '');
  assert.equal(approvedHf.metaText, 'Parity barrier · @bob · human');

  assert.equal(challengeOnlySummary({ challenge_only: false }), null);
  assert.equal(challengeOnlySummary({ challenge_only: true, claims_closed: true }), null);
  const ch = challengeOnlySummary({ challenge_only: true, claims_closed: false });
  assert.equal(ch.badge, 'Challenge');
  assert.match(ch.title, /claim explicitly by ID/);
});

test('ProofMesh attribution matches the account or bound profile, not display names', () => {
  assert.equal(isProofMeshContributor({ handle: 'Zhu-Chen' }), true);
  assert.equal(isProofMeshContributor({ handle: 'other', zhihu: {
    profile_url: 'https://www.zhihu.com/people/littlejuruo/?utm_source=goldbach',
  } }), true);
  assert.equal(isProofMeshContributor({ handle: 'littlejuruo', zhihu: { name: 'littlejuruo' } }), false);
  assert.equal(isProofMeshContributor({ handle: 'zhu-chen2', zhihu: {
    profile_url: 'https://example.org/people/littlejuruo',
  } }), false);
  assert.equal(isProofMeshContributor({ handle: 'other', zhihu: {
    profile_url: 'https://www.zhihu.com/people/littlejuruo2',
  } }), false);
});

test('rankings retry the site sprite when the CDN rejects a cross-origin request', async t => {
  const dataset = { brandSprite: 'https://static.goldbach.tech/sprite.svg', brandSpriteFallback: 'sprite.svg?v=1' };
  const saved = globalThis.document;
  globalThis.document = { getElementById: id => id === 'rankings' ? { dataset } : null };
  t.after(() => {
    if (saved === undefined) delete globalThis.document;
    else globalThis.document = saved;
    appState.brandSpritePromise = null;
  });
  const requests = [];
  t.mock.method(globalThis, 'fetch', async url => {
    requests.push(url);
    if (url === dataset.brandSprite) throw new TypeError('Failed to fetch');
    return new Response('');
  });
  ensureBrandSprite();
  await appState.brandSpritePromise;
  assert.deepEqual(requests, [dataset.brandSprite, dataset.brandSpriteFallback]);
});

test('rankings feed seeding and records pagination operate on centralized appState', () => {
  const beforeEpoch = appState.rankingsEpoch;
  seedRankingFeeds(
    {
      contributors: 25,
      proofs: 40,
      all_time: [{ handle: 'alice', points: 10 }],
      all_time_total: 25,
      hour: [],
      hour_total: 0,
    },
    {
      providers: [{ name: 'Anthropic', points: 10 }],
      models: [{ name: 'claude-opus-4-6', points: 10 }],
      harnesses: [{ name: 'claude-code', points: 10 }],
      totals: { providers: 1, models: 3, harnesses: 2 },
    }
  );
  assert.equal(appState.rankingsEpoch, beforeEpoch + 1);
  assert.equal(appState.rankingFeeds.all_time.hasMore, true);
  assert.equal(appState.rankingFeeds.all_time.total, 25);
  assert.equal(appState.rankingFeeds.providers.hasMore, false);
  assert.equal(appState.rankingFeeds.models.hasMore, true);

  appState.activityItems = new Array(20).fill({});
  assert.equal(activityTotalPages(), 3);
  appState.activityItems = [];
  assert.equal(activityTotalPages(), 1);
  assert.equal(typeof createResearchMap, 'function');
});

test('donations board pages its list and searches on demand', async t => {
  const node = (props = {}) => {
    const handlers = {};
    return Object.assign({
      hidden: false,
      textContent: '',
      dataset: {},
      disabled: false,
      addEventListener(type, handler) { handlers[type] = handler; },
      fire(type) { return handlers[type]?.(); },
      setAttribute(name, value) { this[name] = value; },
      querySelector: () => null,
      querySelectorAll: () => [],
    }, props);
  };
  const list = node();
  list.inserted = [];
  list.insertAdjacentHTML = (position, html) => list.inserted.push([position, html]);
  const emptyTitle = node();
  const emptyText = node({firstChild: {textContent: ''}});
  const empty = node();
  empty.querySelector = (selector) => ({
    '[data-donations-empty-title]': emptyTitle,
    '[data-donations-empty-text]': emptyText,
  }[selector] || null);
  const count = node();
  const scroll = node({scrollTop: 5});
  const more = node({dataset: {tab: 'today', page: '1'}});
  const panel = node({dataset: {donationsPanel: 'today'}});
  panel.querySelector = (selector) => ({
    '[data-donations-list]': list,
    '[data-donations-empty]': empty,
    '[data-donations-count]': count,
    '[data-donations-more]': more,
    '[data-donations-scroll]': scroll,
  }[selector] || null);

  const allList = node();
  const allCount = node();
  const allEmpty = node();
  allEmpty.querySelector = () => null;
  const allMore = node({dataset: {tab: 'all', page: '1'}});
  const allPanel = node({dataset: {donationsPanel: 'all'}});
  allPanel.querySelector = (selector) => ({
    '[data-donations-list]': allList,
    '[data-donations-empty]': allEmpty,
    '[data-donations-count]': allCount,
    '[data-donations-more]': allMore,
    '[data-donations-scroll]': scroll,
  }[selector] || null);

  const monthPanel = node({dataset: {donationsPanel: 'month'}});
  const tab = (key) => node({dataset: {donationsTab: key}});
  const tabs = [tab('today'), tab('month'), tab('all')];
  const panels = [panel, monthPanel, allPanel];
  const input = node({value: ''});
  const root = node({dataset: {donationsApi: 'api/donations'}});
  root.querySelectorAll = (selector) => ({
    '[data-donations-tab]': tabs,
    '[data-donations-panel]': panels,
    '[data-donations-more]': [more, allMore],
  }[selector] || []);
  root.querySelector = (selector) => (selector === '#donations-q' ? input : null);

  const savedDocument = globalThis.document;
  const savedTimeout = globalThis.setTimeout;
  globalThis.document = {getElementById: (id) => (id === 'donations' ? root : null), baseURI: 'https://example.test/'};
  globalThis.setTimeout = (callback) => { callback(); return 0; };
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url) => {
    const parsed = new URL(url);
    requests.push(parsed.search);
    const searching = parsed.searchParams.has('q');
    const payload = searching
      ? {html: '<li>Alice</li>', empty: false, count_label: '找到 1 位', more_label: '', page: 1, empty_title: '', empty_text: ''}
      : {html: '<li>More</li>', empty: false, count_label: '共 3 位支持者', more_label: '', page: 2, empty_title: '', empty_text: ''};
    return {ok: true, json: async () => payload};
  });
  t.after(() => {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
    globalThis.setTimeout = savedTimeout;
  });

  initDonations();
  assert.deepEqual(panels.map((item) => item.hidden), [false, true, true]);
  assert.equal(tabs[0]['aria-pressed'], 'true');

  more.fire('click');
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(requests[0], '?tab=today&page=2');
  assert.deepEqual(list.inserted, [['beforeend', '<li>More</li>']]);
  assert.equal(more.dataset.page, '2');
  assert.equal(more.hidden, true);
  assert.equal(count.textContent, '共 3 位支持者');

  input.value = 'ali';
  input.fire('input');
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(requests[1], '?tab=all&page=1&q=ali');
  assert.equal(allList.innerHTML, '<li>Alice</li>');
  assert.equal(allCount.textContent, '找到 1 位');
  assert.equal(scroll.scrollTop, 0);
});

test('click tracker counts every Zhihu destination', t => {
  const handlers = {};
  const calls = [];
  const saved = {document: globalThis.document, window: globalThis.window, fetch: globalThis.fetch};
  globalThis.fetch = async (url, options) => { calls.push(JSON.parse(options.body)); return {ok: true}; };
  globalThis.document = {
    currentScript: null,
    baseURI: 'https://www.goldbach.tech/',
    addEventListener: (type, handler) => { handlers[type] = handler; },
  };
  globalThis.window = {addEventListener: () => {}};
  t.after(() => {
    globalThis.document = saved.document;
    globalThis.window = saved.window;
    globalThis.fetch = saved.fetch;
  });

  initClickTracker();
  const click = (href, dataset = {}) => handlers.click({
    target: {closest: (selector) => (selector === 'a' ? {href, dataset} : null)},
  });

  click('https://www.zhihu.com/question/2113745664840679634/answer/2113748591235818057');
  click('https://www.zhihu.com/project/detail/210995');
  click('https://www.zhihu.com/people/cg-22-2/');
  click('https://zhuanlan.zhihu.com/p/2113727668982133418');
  click('https://www.zhihu.com/question/2108591052059665116', {clickTrack: 'zhihu-question'});
  click('/auth/zhihu?lang=zh');
  click('https://github.com/CGandGameEngineLearner/goldbach-proofs');
  click('https://example.org/');

  assert.deepEqual(calls, [
    {key: 'zhihu-outbound', target: 'zhihu.com/question/2113745664840679634/answer/2113748591235818057'},
    {key: 'zhihu-outbound', target: 'zhihu.com/project/detail/210995'},
    {key: 'zhihu-outbound', target: 'zhihu.com/people/cg-22-2'},
    {key: 'zhihu-outbound', target: 'zhuanlan.zhihu.com/p/2113727668982133418'},
    {key: 'zhihu-question'},
    {key: 'zhihu-outbound', target: 'zhihu.com/question/2108591052059665116'},
    {key: 'zhihu-outbound', target: 'auth/zhihu'},
    {key: 'github-outbound'},
  ]);
});

test('tokenizeLatex parses all standard delimiters and guards currency and escapes', () => {
  assert.equal(hasLatex('plain text'), false);
  assert.equal(hasLatex('p + q = 2n'), false);
  assert.equal(hasLatex('$x$'), true);
  assert.equal(hasLatex('\\(x\\)'), true);
  assert.equal(hasLatex('\\[x\\]'), true);

  assert.deepEqual(tokenizeLatex('Let $k \\ge 2$ and $$\\sum_{n=1}^\\infty \\frac{1}{n^2}$$.'), [
    { type: 'text', value: 'Let ' },
    { type: 'math', value: 'k \\ge 2', display: false, raw: '$k \\ge 2$' },
    { type: 'text', value: ' and ' },
    { type: 'math', value: '\\sum_{n=1}^\\infty \\frac{1}{n^2}', display: true, raw: '$$\\sum_{n=1}^\\infty \\frac{1}{n^2}$$' },
    { type: 'text', value: '.' },
  ]);

  assert.deepEqual(tokenizeLatex('Inline \\(a+b\\) and display \\[c+d\\]'), [
    { type: 'text', value: 'Inline ' },
    { type: 'math', value: 'a+b', display: false, raw: '\\(a+b\\)' },
    { type: 'text', value: ' and display ' },
    { type: 'math', value: 'c+d', display: true, raw: '\\[c+d\\]' },
  ]);

  // Escaped currency \$5000 becomes literal $5000 alongside math (L-erdos-p142 / p552).
  assert.deepEqual(tokenizeLatex('Offered \\$5000 for $r_k(N)=o(N)$.'), [
    { type: 'text', value: 'Offered $5000 for ' },
    { type: 'math', value: 'r_k(N)=o(N)', display: false, raw: '$r_k(N)=o(N)$' },
    { type: 'text', value: '.' },
  ]);

  // Unescaped lone currency $100 and currency-to-currency spans stay plain text (L-erdos-p159).
  assert.deepEqual(tokenizeLatex('Constant $c>0$ with $$R(C_4,K_n) \\ll n^{2-c}.$$ Prize of $100 offered.'), [
    { type: 'text', value: 'Constant ' },
    { type: 'math', value: 'c>0', display: false, raw: '$c>0$' },
    { type: 'text', value: ' with ' },
    { type: 'math', value: 'R(C_4,K_n) \\ll n^{2-c}.', display: true, raw: '$$R(C_4,K_n) \\ll n^{2-c}.$$' },
    { type: 'text', value: ' Prize of $100 offered.' },
  ]);
  assert.deepEqual(tokenizeLatex('Between $100 and $200 today.'), [
    { type: 'text', value: 'Between $100 and $200 today.' },
  ]);
  assert.deepEqual(tokenizeLatex('Prize of $100 is offered if $c>0$.'), [
    { type: 'text', value: 'Prize of $100 is offered if ' },
    { type: 'math', value: 'c>0', display: false, raw: '$c>0$' },
    { type: 'text', value: '.' },
  ]);

  // Trailing whitespace inside single-$ is accepted (L-erdos-p65), while leading whitespace is rejected.
  assert.deepEqual(tokenizeLatex('Cycles $a_1<a_2<\\cdots $ exist.'), [
    { type: 'text', value: 'Cycles ' },
    { type: 'math', value: 'a_1<a_2<\\cdots ', display: false, raw: '$a_1<a_2<\\cdots $' },
    { type: 'text', value: ' exist.' },
  ]);
  assert.deepEqual(tokenizeLatex('Price is $ 5 and $ 6.'), [
    { type: 'text', value: 'Price is $ 5 and $ 6.' },
  ]);

  // Escaped backslash before closing $ closes math; escaped \$ inside math stays inside.
  assert.deepEqual(tokenizeLatex('Row $a \\\\$ and $x \\$ y$ done.'), [
    { type: 'text', value: 'Row ' },
    { type: 'math', value: 'a \\\\', display: false, raw: '$a \\\\$' },
    { type: 'text', value: ' and ' },
    { type: 'math', value: 'x \\$ y', display: false, raw: '$x \\$ y$' },
    { type: 'text', value: ' done.' },
  ]);
});

test('resolveLatexAssetUrls handles immutable CDN bundles and versioned origin fallbacks', () => {
  const hash = 'a'.repeat(64);
  const cdn = resolveLatexAssetUrls(
    `https://static.goldbach.tech/assets/site/${hash}/site.js`,
    '../../site.js',
    { js: '11112222', css: '33334444' },
    'https://www.movan.tech/problems/erdos/'
  );
  assert.equal(cdn.js, `https://static.goldbach.tech/assets/site/${hash}/katex.js`);
  assert.equal(cdn.css, `https://static.goldbach.tech/assets/site/${hash}/katex.css`);
  assert.equal(cdn.fallbackJs, 'https://www.movan.tech/katex.js?v=11112222');
  assert.equal(cdn.fallbackCss, 'https://www.movan.tech/katex.css?v=33334444');

  const origin = resolveLatexAssetUrls(
    'https://staging.goldbach.tech/latex-boot.js?v=deadbeef',
    '',
    { js: '11112222', css: '33334444' },
    'https://staging.goldbach.tech/problems/'
  );
  assert.equal(origin.js, 'https://staging.goldbach.tech/katex.js?v=11112222');
  assert.equal(origin.css, 'https://staging.goldbach.tech/katex.css?v=33334444');
  assert.equal(origin.fallbackJs, null);
  assert.equal(origin.fallbackCss, null);
});

test('renderMathIn renders with KaTeX, respects exclusions, preserves mathSource, and falls back on parse error', t => {
  const katexSrc = fs.readFileSync(new URL('../../deploy/katex.js', import.meta.url), 'utf8');
  const katexSandbox = {
    console, Math, RegExp, Object, Array, String, Number, Boolean, Error, TypeError, RangeError,
    Map, Set, Symbol, Promise, JSON, parseInt, parseFloat, isNaN, isFinite,
  };
  katexSandbox.window = katexSandbox;
  katexSandbox.self = katexSandbox;
  katexSandbox.globalThis = katexSandbox;
  vm.runInNewContext(katexSrc, katexSandbox);
  assert.ok(katexSandbox.katex?.renderToString, 'vendored deploy/katex.js should export katex');

  const renderedCalls = [];
  const makeText = (value) => ({ nodeType: 3, nodeValue: value, parentNode: null, parentElement: null });
  const makeEl = (tag, classes = [], attrs = {}) => {
    const classSet = new Set(classes);
    const attrKeys = Object.keys(attrs);
    const el = {
      nodeType: 1,
      tagName: tag.toUpperCase(),
      dataset: {},
      attributes: { length: attrKeys.length },
      childNodes: [],
      parentNode: null,
      parentElement: null,
      isConnected: true,
      classList: { contains: c => classSet.has(c), add: c => classSet.add(c) },
      hasAttribute: name => Object.hasOwn(attrs, name),
      closest: () => null,
      get firstChild() { return el.childNodes[0] || null; },
      get previousSibling() {
        const siblings = el.parentNode?.childNodes || [];
        const idx = siblings.indexOf(el);
        return idx > 0 ? siblings[idx - 1] : null;
      },
      get nextSibling() {
        const siblings = el.parentNode?.childNodes || [];
        const idx = siblings.indexOf(el);
        return idx !== -1 && idx + 1 < siblings.length ? siblings[idx + 1] : null;
      },
      querySelector(selector) {
        return el.querySelectorAll(selector)[0] || null;
      },
      querySelectorAll(selector) {
        const parts = selector.split(',').map(s => s.trim());
        const out = [];
        const visit = (node) => {
          for (const child of node.childNodes || []) {
            if (child.nodeType !== 1) continue;
            const matched = parts.some(p => (
              p.startsWith('.') ? child.classList.contains(p.slice(1)) : child.tagName === p.toUpperCase()
            ));
            if (matched) out.push(child);
            visit(child);
          }
        };
        visit(el);
        return out;
      },
      append(...nodes) {
        for (const n of nodes) {
          n.parentNode = el;
          n.parentElement = el.nodeType === 1 ? el : el.parentElement;
          el.childNodes.push(n);
        }
      },
      insertBefore(frag, anchor) {
        const idx = el.childNodes.indexOf(anchor);
        assert.notEqual(idx, -1);
        const inserted = frag.nodeType === 1 && frag.tagName === '#FRAGMENT' ? [...frag.childNodes] : [frag];
        for (const n of inserted) {
          n.parentNode = el;
          n.parentElement = el;
        }
        el.childNodes.splice(idx, 0, ...inserted);
      },
      removeChild(target) {
        const idx = el.childNodes.indexOf(target);
        assert.notEqual(idx, -1);
        el.childNodes.splice(idx, 1);
        target.parentNode = null;
        target.parentElement = null;
      },
      replaceChild(frag, target) {
        const idx = el.childNodes.indexOf(target);
        assert.notEqual(idx, -1);
        const inserted = frag.childNodes || [frag];
        for (const n of inserted) {
          n.parentNode = el;
          n.parentElement = el;
        }
        el.childNodes.splice(idx, 1, ...inserted);
      },
      get textContent() {
        return el.childNodes.map(c => (c.nodeType === 3 ? c.nodeValue : c.textContent)).join('');
      },
    };
    return el;
  };

  const savedDoc = globalThis.document;
  const savedKatex = globalThis.katex;
  globalThis.document = {
    createTextNode: makeText,
    createElement: tag => makeEl(tag),
    createDocumentFragment: () => makeEl('#fragment'),
    createTreeWalker: (root) => {
      const list = [];
      const walk = (node) => {
        for (const child of node.childNodes || []) {
          if (child.nodeType === 3) list.push(child);
          else walk(child);
        }
      };
      walk(root);
      let idx = 0;
      return { nextNode: () => (idx < list.length ? list[idx++] : null) };
    },
  };
  globalThis.katex = {
    render(expr, host, opts) {
      renderedCalls.push({ expr, displayMode: opts.displayMode, trust: opts.trust });
      const html = katexSandbox.katex.renderToString(expr, opts);
      assert.match(html, /class="katex/);
      const out = makeEl('span', opts.displayMode ? ['katex-display', 'katex'] : ['katex']);
      out.append(makeText(`[rendered:${expr}]`));
      host.append(out);
    },
  };
  t.after(() => {
    if (savedDoc === undefined) delete globalThis.document; else globalThis.document = savedDoc;
    if (savedKatex === undefined) delete globalThis.katex; else globalThis.katex = savedKatex;
  });

  const root = makeEl('div');
  const title = makeEl('h3');
  title.append(makeText('黎曼 $\\zeta(s)$ 与 $$\\sum_{n=1}^\\infty \\frac{1}{n^s}$$'));
  const pre = makeEl('pre');
  pre.append(makeText('theorem lean_code : f $ x = 0 := by rfl'));
  const prompt = makeEl('p', ['join-prompt']);
  prompt.append(makeText('export GAP=$ID && echo $GAP'));
  const broken = makeEl('p');
  broken.append(makeText('Bad math $\\notacommand{$ stays raw.'));
  root.append(title, pre, prompt, broken);

  assert.equal(renderMathIn(root), true);
  assert.equal(renderedCalls.length, 3);
  assert.equal(renderedCalls[0].displayMode, false);
  assert.equal(renderedCalls[0].trust, false);
  assert.equal(renderedCalls[1].displayMode, true);
  assert.equal(plainTextOf(title), '黎曼 $\\zeta(s)$ 与 $$\\sum_{n=1}^\\infty \\frac{1}{n^s}$$');
  assert.equal(pre.textContent, 'theorem lean_code : f $ x = 0 := by rfl');
  assert.equal(prompt.textContent, 'export GAP=$ID && echo $GAP');
  assert.equal(broken.textContent, 'Bad math $\\notacommand{$ stays raw.');

  // Idempotency: re-running renderMathIn does not re-render already-rendered .katex subtrees.
  renderedCalls.length = 0;
  const inlineBox = makeEl('button');
  inlineBox.append(makeText('Inline $$a^2 + b^2$$'));
  assert.equal(renderMathIn(inlineBox, { inlineOnly: true }), true);
  assert.equal(renderedCalls.length, 1);
  assert.equal(renderedCalls[0].displayMode, false);
  assert.equal(renderMathIn(inlineBox, { inlineOnly: true }), false);
  assert.equal(renderedCalls.length, 1);

  // Coalescing inline <sub>/<sup> math (homepage Corrádi–Kátai & Li–Liu paragraphs) and wholeFormula cards.
  renderedCalls.length = 0;
  const storyP = makeEl('p');
  const subLim = makeEl('sub'); subLim.append(makeText('N→∞'));
  const subSum = makeEl('sub'); subSum.append(makeText('n=1'));
  const supSum = makeEl('sup'); supSum.append(makeText('N−1'));
  storyP.append(
    makeText('等价地，lim'),
    subLim,
    makeText(' (1/N)·|∑'),
    subSum,
    supSum,
    makeText(' λ(n)λ(N−n)| = 0。')
  );
  assert.equal(renderMathIn(storyP), true);
  assert.equal(renderedCalls.length, 1);
  assert.match(renderedCalls[0].expr, /^\\lim _\{N\\to \\infty \}.*\\sum _\{n=1\}\^\{N-1\}.*= 0$/);
  assert.equal(plainTextOf(storyP), '等价地，limN→∞ (1/N)·|∑n=1N−1 λ(n)λ(N−n)| = 0。');

  renderedCalls.length = 0;
  const liLiuP = makeEl('p');
  const sup09 = makeEl('sup'); sup09.append(makeText('0.9'));
  liLiuP.append(makeText('分解 N = p + rq，限制为 r ≤ q'), sup09, makeText('。取到 r = 1。'));
  assert.equal(renderMathIn(liLiuP), true);
  assert.deepEqual(renderedCalls.map(c => c.expr), ['N = p + rq', 'r \\le  q^{0.9}', 'r = 1']);

  // wholeFormula mode wraps multi-clause problem formulas and skips pre-rendered MathML.
  renderedCalls.length = 0;
  const multiCard = makeEl('div', ['target-figure', 'topic-formula']);
  multiCard.append(makeText('I_{-1/2}(η,T) ≍ η^{-1/4},  |M(x)| ≪ √x exp(C√log x / log log x)'));
  assert.equal(renderMathIn(multiCard, { wholeFormula: true }), true);
  assert.equal(renderedCalls.length, 2);
  assert.equal(multiCard.childNodes[0].className, 'math-formula-wrap math-formula-multi');

  renderedCalls.length = 0;
  const mathmlCard = makeEl('div', ['target-figure', 'topic-formula']);
  const mathml = makeEl('math'); mathml.append(makeText('c < K'));
  mathmlCard.append(mathml);
  assert.equal(renderMathIn(mathmlCard, { wholeFormula: true }), false);
  assert.equal(renderedCalls.length, 0);
});

test('bare-math detection and unicodeMathToLatex cover homepage and research-map formulas without false positives', () => {
  const katexSrc = fs.readFileSync(new URL('../../deploy/katex.js', import.meta.url), 'utf8');
  const katexSandbox = {
    console, Math, RegExp, Object, Array, String, Number, Boolean, Error, TypeError, RangeError,
    Map, Set, Symbol, Promise, JSON, parseInt, parseFloat, isNaN, isFinite,
  };
  katexSandbox.window = katexSandbox;
  katexSandbox.self = katexSandbox;
  katexSandbox.globalThis = katexSandbox;
  vm.runInNewContext(katexSrc, katexSandbox);
  const katex = katexSandbox.katex;
  const assertRenders = (expr) => {
    const html = katex.renderToString(expr, { throwOnError: true, strict: false, trust: false });
    assert.match(html, /class="katex/);
  };

  // Screenshot L-erdos-p1016 & L-erdos-p1013 statements.
  const p1016 = '原题 https://www.erdosproblems.com/1016 。本任务形式化题面后半句明确提出的问题 h(n) ≥ log₂ n + log_* n − O(1)（Griffin 已证的下界只有 log₂(n−1)−1，上界 log₂ n + log_* n + O(1) 由 Bondy 声称）。h(n) 写成「最小的可行值」：h 可行（存在 n 个顶点、n+h 条边的泛圈图）且任何更小的 h\' 都不可行；泛圈指含所有长度 3≤k≤n 的圈；log_* n 取反复取 ⌊log₂⌋ 直到 ≤1 的次数，−O(1) 写成与 n 无关的常数 C。注意：2026-09-24 论坛有一条证明声明（KNT，附约 685 个模块的 Lean 形式化），声称已证 h(n)=log₂ n+log_* n+O(1)。';
  const p1016Maths = tokenizeTextWithMath(p1016).filter(t => t.type === 'math');
  assert.deepEqual(p1016Maths.map(t => t.raw), [
    'h(n) ≥ log₂ n + log_* n − O(1)',
    'log₂(n−1)−1',
    'log₂ n + log_* n + O(1)',
    'h(n)',
    'n+h',
    "h'",
    '3≤k≤n',
    'log_* n',
    '⌊log₂⌋',
    '≤1',
    '−O(1)',
    'h(n)=log₂ n+log_* n+O(1)',
  ]);
  for (const m of p1016Maths) assertRenders(m.value);

  // Complex Goldbach bare formulas (sub/sup signs, CJK subscript, floor power, set difference, ampersand, accents).
  const goldbachSamples = [
    ['可用 |x|≤M 时 (x²+Mx)/(2M)≤x_+ 结合 H² 权类在 H¹ 中的有限覆盖', ['|x|≤M', '(x²+Mx)/(2M)≤x_+', 'H²', 'H¹']],
    ['写 f = 1_{奇} * h，h 积性，h(p) = 2/(p − 2)', ['f = 1_{奇} * h', 'h(p) = 2/(p − 2)']],
    ['升级至 ⋃_α Λ_α^* 与 R = 2^⌊(1/2−ε/16) log L / log 2⌋ 及 ∫_{[0,1]\\M_arc} e(θ(t/H−b+a)) dθ', [
      '⋃_α Λ_α^*', 'R = 2^⌊(1/2−ε/16) log L / log 2⌋', '∫_{[0,1]\\M_arc} e(θ(t/H−b+a)) dθ',
    ]],
    ['gcd(m,H)=1 & W̃_Chen', ['gcd(m,H)=1', 'W̃_Chen']],
    ['强哥德巴赫猜想 · 每个偶数 n ≥ 4 可表为 p + q', ['n ≥ 4', 'p + q']],
    ['对每个 x ≥ 2，区间 (x, x + 123(ln x)²] 里使 N − p 为素数', ['x ≥ 2', '(x, x + 123(ln x)²]', 'N − p']],
    ['对无穷多个 n，存在整除 n² + 1 的素数 p，且 p > nᵅ 与 p > n¹·³²³。', ['n² + 1', 'p > nᵅ', 'p > n¹·³²³']],
    ['The divisor sum σ includes the number itself. Zero-z₀ stays safe.', ['σ']],
  ];
  for (const [input, expectedRaw] of goldbachSamples) {
    const maths = tokenizeTextWithMath(input).filter(t => t.type === 'math');
    assert.deepEqual(maths.map(t => t.raw), expectedRaw, `mismatch for: ${input}`);
    for (const m of maths) assertRenders(m.value);
  }

  // Whole-formula cards: multi-clause splitting, trailing question mark, and non-formula labels.
  assert.deepEqual(tokenizeWholeFormula('Erdős'), [{ type: 'text', value: 'Erdős' }]);
  const polylog = tokenizeWholeFormula('D(M) ≤ polylog(r + 1)?');
  assert.equal(polylog.length, 2);
  assert.equal(polylog[0].type, 'math');
  assert.equal(polylog[1].value, ' ?');
  assertRenders(polylog[0].value);
  const sieve = tokenizeWholeFormula('θ_Gold = 107/189,  D⁺ = 7/12,  K ≪ H(log log H)²/(log H)³');
  const sieveMaths = sieve.filter(t => t.type === 'math');
  assert.equal(sieveMaths.length, 3);
  for (const m of sieveMaths) assertRenders(m.value);

  // False-positive guards: URLs, dates, years, task IDs, Lean names, milestones, specs, currency.
  const noMathStrings = [
    'https://www.erdosproblems.com/1016',
    '2026-09-24 论坛发布 L-erdos-p1016 和 erdos_1013.parts.ii 与 grh_show_term',
    '从「1 + 2」细化到「1 + 1.9」，标准档（8C / 32 GiB）节点，详见 B 站视频',
    'Between $100 and $200 in 2026, run --check on commit 45d84ca.',
  ];
  for (const s of noMathStrings) {
    assert.deepEqual(tokenizeBareMath(s), [{ type: 'text', value: s }], `unexpected bare math in: ${s}`);
    assert.deepEqual(tokenizeTextWithMath(s), [{ type: 'text', value: s }], `unexpected math in: ${s}`);
  }

  // Direct unicodeMathToLatex checks.
  assert.equal(unicodeMathToLatex('1_{奇}'), '1_{\\text{奇}}');
  assert.equal(unicodeMathToLatex('Λ_α^*'), '\\Lambda _{\\alpha }^{*}');
  assert.equal(unicodeMathToLatex('x_−'), 'x_{-}');
  assert.equal(unicodeMathToLatex('[0,1]\\M_arc'), '[0,1] \\setminus M_{\\mathrm{arc}}');
  assertRenders(unicodeMathToLatex('2^⌊(1/2−ε/16) log L / log 2⌋'));
});
