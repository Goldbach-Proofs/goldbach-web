/*
 * 【模块职责】路线筛选、引理状态机、任务表分页与详情弹窗（tasks.mjs）
 * 【设计意图】将任务浏览与详情交互内聚为单一业务模块，显式读写 `appState`；
 *            把核心状态判断（`gapStatus` / `canClaim` / `assigned`）纯化，支持原生 Node ESM 单元测试。
 * 【核心实现】导出 `programOf`、`programName`、`assigned`、`gapStatus`、`canClaim`、`rememberTasks`、
 *            `renderProgramCounts`、`chooseProgram`、`updateRouteActivity`、`openGap`、`drawGapDetail`、
 *            `lemmaRow`、`renderLemmas`、`setPage` 与事件总绑定 `initTasks()`。
 */

import { fetchHardFlagPermission, invalidateTaskDetail, loadDisclosure, loadTaskDetail, loadTaskPage, submitHardFlag } from './api.mjs';
import { PAGE_SIZE, lang, locale, problemFlag, repository, strings } from './config.mjs';
import { anchor, bindPromptCopy, closedClaimLabel, element, messageRow, reportLabel, runLink, verdictTag } from './dom.mjs';
import { additionalProofEvidence, cutEvidence, dependencyEvidence, taskClaimMetrics } from './evidence.mjs';
import { plainTextOf, renderMathIn } from './latex.mjs';
import { appState, dom } from './state.mjs';

export function programOf(gap) {
  if (dom.programs.has(gap.route_id)) return gap.route_id;
  if (dom.programs.has(gap.track)) return gap.track;
  if (dom.programs.has(gap.program)) return gap.program;
  return gap.route_id || gap.track || 'unclassified';
}

export function programName(key) {
  return plainTextOf(dom.programs.get(key)?.querySelector('.program-name'));
}

export function assigned(gap) {
  return !gap.proved && Object.hasOwn(strings.assignments, appState.assignments[gap.id]);
}

export function gapStatus(gap) {
  if (gap.refutation) {
    const verified = gap.refutation.status === 'verified';
    const label = lang === 'zh' ? (verified ? '已证伪' : '反证待核验') : (verified ? 'Refuted' : 'Refutation under review');
    return { label, kind: 'occupied', style: 'in-progress' };
  }
  if (gap.resolved && !gap.proved) return { label: lang === 'zh' ? '已解决' : 'Resolved', kind: 'verified', style: 'accepted' };
  if (gap.proved) return { label: strings.proved, kind: 'verified', style: 'accepted' };
  if (gap.claims_closed) return { label: closedClaimLabel(gap), kind: 'closed', style: '' };
  if (assigned(gap)) {
    return { label: strings.assignments[appState.assignments[gap.id]], kind: 'occupied', style: 'in-progress' };
  }
  return { label: strings.open, kind: 'available', style: '' };
}

export function canClaim(gap) {
  if (gap.claims_closed) return false;
  if (gap.reward_pool?.closes_at) return Date.now() < gap.reward_pool.closes_at * 1000;
  return !gap.refutation && !gap.proved && !gap.resolved && (!assigned(gap) || gap.parallel === true);
}

export function challengeOnlySummary(gap) {
  if (!gap?.challenge_only || gap.claims_closed) return null;
  return {
    badge: lang === 'zh' ? '核心挑战' : 'Challenge',
    title: lang === 'zh' ? '核心开放难题 · 仅按 ID 主动挑战' : 'Open research challenge · claim explicitly by ID',
  };
}

export function hardFlagSummary(gap) {
  const hf = gap?.hard_flag;
  if (!hf || typeof hf !== 'object') return null;
  const pending = Boolean(hf.pending_review || hf.status === 'pending_review');
  const title = lang === 'zh'
    ? (hf.label || (pending ? '超难题（待审核）' : '超难题'))
    : (hf.label_en || (pending ? 'Ultra-Hard (Pending Review)' : 'Ultra-Hard'));
  const badge = lang === 'zh' ? '超难题' : 'Ultra-Hard';
  const pendingBadge = pending ? (lang === 'zh' ? '待审核' : 'Pending Review') : '';
  const reason = String(hf.reason_short || '').trim();
  const by = String(hf.flagged_by || '').trim();
  const model = String(hf.model || '').trim();
  const metaParts = [];
  if (reason) metaParts.push(reason);
  if (by) metaParts.push('@' + by);
  if (model) metaParts.push(model);
  return {
    pending,
    title,
    badge,
    pendingBadge,
    reason,
    by,
    model,
    metaText: metaParts.join(' · '),
  };
}

export function canHardFlag(gap) {
  return Boolean(
    gap
    && !gap.hard_flag
    && !gap.proved
    && !gap.resolved
    && !gap.refutation
    && !gap.claims_closed
  );
}

export function rememberTasks(rows) {
  for (const gap of rows) {
    appState.gapRoutes.set(gap.id, programOf(gap));
    if (gap.assignment) appState.assignments[gap.id] = gap.assignment;
    else delete appState.assignments[gap.id];
  }
}

export function renderProgramCounts(programCounts) {
  for (const [key, button] of dom.programs) {
    const { total = 0, verified = 0, active = 0 } = programCounts[key] || {};
    button.classList.toggle('route-active', active > 0);
    button.querySelector('.program-count').textContent = strings.programCount(verified, total)
      + ' · ' + active + (lang === 'zh' ? ' 进行中' : ' in progress');
  }
}

export function chooseProgram(program) {
  appState.selectedProgram = program;
  for (const [key, button] of dom.programs) {
    button.setAttribute('aria-pressed', String(key === program));
  }
  dom.mapContext.textContent = programName(program) || strings.allPrograms;
  dom.mapReset.hidden = !program;
  appState.lemmaPage = 1;
  if (appState.lemmaListRequested) renderLemmas();
  appState.researchMap?.setProgram(program);
}

export function updateRouteActivity(panels) {
  for (const panel of document.querySelectorAll('[data-route-panel]')) {
    const { working = 0, submitted = 0, checking = 0, proved = 0 } = panels[panel.dataset.routePanel] || {};
    const states = { working, submitted, checking };
    panel.classList.toggle('route-active', working + submitted + checking > 0);
    const parts = Object.keys(states).filter(key => states[key])
      .map(key => states[key] + ' ' + strings.assignments[key]);
    parts.push(proved + (lang === 'zh' ? ' 已核验' : ' verified'));
    panel.querySelector('[data-route-status]').textContent = ' · ' + parts.join(' · ');
  }
}

export function openGap(id) {
  appState.selectedGap = id;
  renderGapDetail();
  if (!dom.lemmaDialog.open) dom.lemmaDialog.showModal();
  dom.detailContent.scrollTop = 0;
}

export function renderGapDetail() {
  const id = appState.selectedGap;
  if (!id) return;
  const placeholder = element('div');
  dom.detailContent.replaceChildren(placeholder);
  loadDisclosure(placeholder, () => loadTaskDetail(id), detail => {
    rememberTasks([detail]);
    drawGapDetail(detail);
  });
}

function renderHardFlagBanner(gap) {
  const summary = hardFlagSummary(gap);
  if (!summary) return null;
  const banner = element('div', undefined, 'hard-flag-banner' + (summary.pending ? ' is-pending' : ''));
  const head = element('div', undefined, 'hard-flag-banner-head');
  head.append(element('strong', summary.title, 'hard-flag-banner-title'));
  if (summary.pendingBadge) {
    head.append(element('span', summary.pendingBadge, 'hard-flag-pending'));
  }
  const reasonLine = element('p', (lang === 'zh' ? '说明理由：' : 'Reason: ') + summary.reason, 'hard-flag-banner-reason');
  const attrParts = [];
  if (summary.by) attrParts.push((lang === 'zh' ? '标记人：' : 'Flagged by: ') + '@' + summary.by);
  if (summary.model) attrParts.push((lang === 'zh' ? '使用模型：' : 'Model: ') + summary.model);
  const metaLine = element('p', attrParts.join(' · '), 'hard-flag-banner-meta');
  const noteText = summary.pending
    ? (lang === 'zh'
      ? '该题已由其他同学标记并进入待审核队列，不再允许重复标记；审核通过后标记人将获 +15 积分。'
      : 'Already flagged and awaiting review; duplicate flagging is disabled. Approval awards +15 pts to the flagger.')
    : (lang === 'zh'
      ? '该题已被审核确认为阶段性超难题，不可重复标记；仍欢迎有新思路的同学继续尝试攻克。'
      : 'Reviewed and confirmed as a current-stage ultra-hard problem; duplicate flagging is disabled, while new proof attempts remain welcome.');
  const noteLine = element('p', noteText, 'hard-flag-banner-note');
  banner.append(head, reasonLine, metaLine, noteLine);
  return banner;
}

function renderHardFlagForm(gap) {
  const panel = element('details', undefined, 'hard-flag-panel');
  panel.append(element(
    'summary',
    lang === 'zh' ? '标记为超难题（附 15 字理由 · 审核通过 +15 积分）' : 'Flag as Ultra-Hard (≤15-char reason · +15 pts if approved)'
  ));
  const body = element('div', undefined, 'hard-flag-panel-body');
  const hint = element(
    'p',
    lang === 'zh'
      ? '仅用于现阶段不可能完全解决的题目。审核通过 +15 积分；审核失败将收回标记权（需人工联系管理员补回）。每人最多同时 2 条待审核。'
      : 'Only for problems currently impossible to completely solve. Approved flags earn +15 pts; rejected flags revoke marking permission until restored by an admin (max 2 pending per user).',
    'hard-flag-hint'
  );
  const permNotice = element('p', '', 'hard-flag-status');
  permNotice.hidden = true;

  const form = element('form', undefined, 'hard-flag-form');
  const reasonLabel = element('label', lang === 'zh' ? '说明理由（4–15 字）' : 'Short reason (4–15 chars)');
  const reasonInput = element('input');
  reasonInput.type = 'text';
  reasonInput.required = true;
  reasonInput.maxLength = 15;
  reasonInput.placeholder = lang === 'zh' ? '如：依赖未证广义黎曼猜想' : 'e.g. Needs open GRH';
  const counter = element('span', '0 / 15', 'hard-flag-counter');
  reasonInput.addEventListener('input', () => {
    const len = [...reasonInput.value.trim().replace(/\s+/g, ' ')].length;
    counter.textContent = `${len} / 15`;
  });
  reasonLabel.append(reasonInput, counter);

  const modelLabel = element('label', lang === 'zh' ? '使用模型（填实际模型名或 human）' : 'Model used (model ID or human)');
  const modelInput = element('input');
  modelInput.type = 'text';
  modelInput.required = true;
  modelInput.maxLength = 96;
  modelInput.placeholder = lang === 'zh' ? '如：claude-opus-4-6 或 human' : 'e.g. claude-opus-4-6 or human';
  modelLabel.append(modelInput);

  const evidenceLabel = element('label', lang === 'zh' ? '补充审核说明（可选，≤500 字，仅审核员可见）' : 'Extended notes for reviewers (optional, ≤500 chars)');
  const evidenceInput = element('textarea');
  evidenceInput.rows = 2;
  evidenceInput.maxLength = 500;
  evidenceInput.placeholder = lang === 'zh' ? '可简述核心卡点、缺失前置定理或失败尝试，帮助审核员判断' : 'Optional blockers or failed attempts for MCP reviewers';
  evidenceLabel.append(evidenceInput);

  const actions = element('div', undefined, 'hard-flag-actions');
  const submitBtn = element('button', lang === 'zh' ? '提交超难题标记' : 'Submit ultra-hard flag', 'button');
  submitBtn.type = 'submit';
  const feedback = element('span', '', 'hard-flag-feedback');
  feedback.setAttribute('role', 'status');
  actions.append(submitBtn, feedback);

  form.append(reasonLabel, modelLabel, evidenceLabel, actions);
  body.append(hint, permNotice, form);
  panel.append(body);

  let permLoaded = false;
  panel.addEventListener('toggle', () => {
    if (!panel.open || permLoaded) return;
    permLoaded = true;
    fetchHardFlagPermission().then(info => {
      if (!panel.isConnected) return;
      if (!info.authenticated) {
        permNotice.hidden = false;
        const cliCmd = `goldbach-cli flag-hard ${gap.id}${problemFlag} --reason "${lang === 'zh' ? '填写4到15字理由' : 'Short reason'}" --model MODEL_ID`;
        permNotice.textContent = info.auth_state === 'link'
          ? (lang === 'zh'
            ? '请先在账号设置页绑定 GitHub 账号后再在网页提交标记，或在终端运行：' + cliCmd
            : 'Link your GitHub account in Settings to flag from the browser, or run: ' + cliCmd)
          : (lang === 'zh'
            ? '请先登录并绑定 GitHub 账号后再在网页提交标记，或在终端使用 CLI 运行：' + cliCmd
            : 'Sign in and link GitHub to flag from the browser, or use the CLI: ' + cliCmd);
        return;
      }
      if (!info.can_flag) {
        permNotice.hidden = false;
        permNotice.classList.add('is-error');
        const why = info.revoked_reason ? (lang === 'zh' ? `（原因：${info.revoked_reason}）` : ` (${info.revoked_reason})`) : '';
        permNotice.textContent = lang === 'zh'
          ? `您的超难题标记权因审核未通过已被收回${why}，请联系管理员人工申请补回标记权。`
          : `Your ultra-hard flagging permission was revoked after a rejected review${why}. Contact an admin to restore it.`;
        submitBtn.disabled = true;
      } else if (info.pending_count >= info.max_pending) {
        permNotice.hidden = false;
        permNotice.textContent = lang === 'zh'
          ? `当前已有 ${info.pending_count} / ${info.max_pending} 条待审核标记，请等待审核完成后再发起新标记。`
          : `You already have ${info.pending_count} / ${info.max_pending} pending flags; wait for review before adding another.`;
        submitBtn.disabled = true;
      }
    }).catch(() => {});
  });

  form.addEventListener('submit', async event => {
    event.preventDefault();
    const reason = reasonInput.value.trim().replace(/\s+/g, ' ');
    const model = modelInput.value.trim();
    const evidence = evidenceInput.value.trim();
    if ([...reason].length < 4 || [...reason].length > 15) {
      feedback.textContent = lang === 'zh' ? '理由须为 4–15 个字符。' : 'Reason must be 4–15 characters.';
      return;
    }
    if (!model) {
      feedback.textContent = lang === 'zh' ? '请填写使用的模型名或 human。' : 'Enter the model ID or human.';
      return;
    }
    submitBtn.disabled = true;
    feedback.textContent = lang === 'zh' ? '提交中…' : 'Submitting…';
    try {
      await submitHardFlag(gap.id, { reason_short: reason, model, evidence });
      invalidateTaskDetail(gap.id);
      renderGapDetail();
      if (appState.lemmaListRequested) renderLemmas();
    } catch (err) {
      submitBtn.disabled = false;
      feedback.textContent = err?.message || (lang === 'zh' ? '提交失败，请稍后重试。' : 'Submission failed.');
    }
  });
  return panel;
}

export function drawGapDetail(gap) {
  try {
    const status = gapStatus(gap);
    const identity = element('div', undefined, 'detail-identity');
    identity.append(element('code', gap.id), verdictTag(status.label, status.style));
    const challengeSummary = challengeOnlySummary(gap);
    if (challengeSummary) {
      const chBadge = element('span', challengeSummary.badge, 'challenge-only-chip');
      chBadge.title = challengeSummary.title;
      identity.append(chBadge);
    }
    const hfSummary = hardFlagSummary(gap);
    if (hfSummary) {
      identity.append(verdictTag(hfSummary.badge, 'rejected'));
      if (hfSummary.pendingBadge) identity.append(verdictTag(hfSummary.pendingBadge, 'in-progress'));
    }
    const role = {
      endpoint: lang === 'zh' ? '与强哥德巴赫猜想等价的总目标' : 'Final target equivalent to strong Goldbach',
      target: lang === 'zh' ? '待突破的解析估计' : 'Open analytic target',
      conditional: lang === 'zh' ? '需使用命题中所列假设' : 'Conditional on the stated hypotheses'
    }[gap.role];
    const challenge = challengeSummary ? challengeSummary.title : '';
    const context = [programName(programOf(gap)), role, challenge].filter(Boolean).join(' · ');
    const detailChildren = [
      identity,
      element('h3', gap.plain_statement[lang]),
      element('p', context, 'detail-context'),
    ];
    const hfBanner = renderHardFlagBanner(gap);
    if (hfBanner) detailChildren.push(hfBanner);
    detailChildren.push(
      taskClaimMetrics(gap),
      gap.answer_review
        ? element('div', gap.question, 'detail-statement detail-question')
        : element('pre', gap.statement, 'detail-statement')
    );
    dom.detailContent.replaceChildren(...detailChildren);

    dom.detailContent.append(cutEvidence(gap));
    const depBlock = dependencyEvidence(gap);
    if (depBlock) dom.detailContent.append(depBlock);
    if (gap.brief?.[lang]) dom.detailContent.append(element('p', gap.brief[lang], 'detail-context'));
    if (gap.source) dom.detailContent.append(anchor(lang === 'zh' ? '阅读来源 ↗' : 'Read the source ↗', gap.source, 'evidence-link'));
    if (canClaim(gap) && gap.parallel) dom.detailContent.append(element('p',
      lang === 'zh' ? '此问题开放给多个参与者独立试证。' : 'This problem accepts independent proof attempts in parallel.', 'detail-context'));
    if (gap.file) {
      const file = element('p', undefined, 'detail-file');
      file.append(element('strong', strings.file), element('code', gap.file));
      dom.detailContent.append(file);
    }
    if (gap.latest) {
      dom.detailContent.append(runLink(gap.latest, strings.latestRun));
    }
    const extraProofs = additionalProofEvidence(gap);
    if (extraProofs) {
      dom.detailContent.append(extraProofs);
    }
    if (gap.refutation && !canClaim(gap)) {
      if (!gap.refutation.handle) {
        const refPr = Number(gap.refutation.pr);
        const refHead = typeof gap.refutation.head === 'string' && /^[a-f0-9]{40}$/.test(gap.refutation.head) ? gap.refutation.head : '';
        const refHref = refPr > 0 ? repository + '/pull/' + refPr : (refHead ? repository + '/commit/' + refHead : '');
        const refLabel = refPr > 0 ? status.label + ' · PR #' + refPr : (refHead ? status.label + ' · ' + refHead.slice(0, 8) : status.label);
        if (refHref) dom.detailContent.append(anchor(refLabel, refHref, 'evidence-link'));
      }
      return;
    }
    if (!canClaim(gap)) {
      const reason = gap.proved ? strings.alreadyVerified : gap.claims_closed ? closedClaimLabel(gap) : strings.occupied;
      dom.detailContent.append(element('p', reason, 'detail-context'));
      return;
    }
    if (gap.readiness === 'awaiting_premises') {
      dom.detailContent.append(element('p', lang === 'zh'
        ? '提示：此题已有活跃的拆题或静态归约前提正在推进，建议优先攻克未证子题。'
        : 'Note: Active cut or static-reduction premises are already open for this target; consider proving the unresolved premises first.', 'detail-context'));
    } else if (gap.readiness === 'blocked_refuted') {
      dom.detailContent.append(element('p', lang === 'zh'
        ? '提示：此题的上游依赖中有命题已被证伪；若要继续，建议寻找独立证明路径或检查命题本身是否可反证。'
        : 'Note: An upstream prerequisite of this task has been refuted; consider an independent proof path or checking whether this task itself can be refuted.', 'detail-context'));
    }
    const join = element('div', undefined, 'detail-join');
    const copy = element('button', strings.copyLemma, 'button button-primary');
    copy.type = 'button';
    const prompt = element('p', strings.lemmaPrompt(gap), 'join-prompt');
    const announcement = element('span', undefined, 'join-feedback');
    announcement.setAttribute('role', 'status');
    bindPromptCopy(copy, prompt, announcement, undefined, 'copy-lemma-prompt');
    join.append(copy, prompt, announcement);
    dom.detailContent.append(join);
    if (canHardFlag(gap)) {
      dom.detailContent.append(renderHardFlagForm(gap));
    }
  } finally {
    renderMathIn(dom.detailContent);
  }
}

export function lemmaRow(gap) {
  const row = element('tr');
  const claim = element('td');
  const button = element('button', gap.plain_statement[lang], 'statement-link');
  button.type = 'button';
  button.addEventListener('click', () => openGap(gap.id));
  claim.append(element('code', gap.id, 'statement-id'), button);
  const challengeSummary = challengeOnlySummary(gap);
  const hfSummary = hardFlagSummary(gap);
  if (challengeSummary || hfSummary) {
    const flagsWrap = element('span', undefined, 'hard-flag-inline');
    if (challengeSummary) {
      const chChip = element('span', challengeSummary.badge, 'challenge-only-chip');
      chChip.title = challengeSummary.title;
      flagsWrap.append(chChip);
    }
    if (hfSummary) {
      flagsWrap.append(element('span', hfSummary.badge, 'hard-flag-chip'));
      if (hfSummary.pendingBadge) {
        flagsWrap.append(element('span', hfSummary.pendingBadge, 'hard-flag-pending'));
      }
      if (hfSummary.metaText) {
        flagsWrap.append(element('span', hfSummary.metaText, 'row-context hard-flag-row-meta'));
      }
    }
    claim.append(flagsWrap);
  }
  const report = reportLabel(gap);
  if (report) claim.append(element('span', report, 'row-context'));
  const context = programName(programOf(gap));
  if (Number.isSafeInteger(gap.points)) {
    const points = gap.points.toLocaleString(locale);
    claim.append(element('span', lang === 'zh' ? points + ' 分' : points + ' pts', 'row-context'));
  }
  if (context) claim.append(element('span', context, 'row-context'));

  const statusCell = element('td');
  const status = gapStatus(gap);
  statusCell.append(verdictTag(status.label, status.style));
  const evidence = element('td');
  if (gap.latest) {
    evidence.append(runLink(gap.latest, strings.latestRun));
  } else {
    evidence.append(element('span', strings.noRun));
  }
  row.append(claim, statusCell, evidence);
  return row;
}

export async function renderLemmas() {
  const request = ++appState.listRequest;
  appState.lemmaListRequested = true;
  try {
    const data = await loadTaskPage({
      page: appState.lemmaPage, q: dom.lemmaSearch.value.trim().slice(0, 500),
      state: dom.lemmaState.value || 'all', program: appState.selectedProgram,
    });
    if (request !== appState.listRequest) return;
    rememberTasks(data.gaps);
    appState.lemmaPage = data.page;
    const maxPage = Math.max(1, Math.ceil(data.total / PAGE_SIZE));
    const offset = (appState.lemmaPage - 1) * PAGE_SIZE;
    dom.lemmaRows.replaceChildren(...(data.gaps.length ? data.gaps.map(lemmaRow) : [messageRow(strings.empty)]));
    renderMathIn(dom.lemmaRows, { inlineOnly: true });
    dom.pageRange.textContent = data.total ? strings.pageRange(offset + 1, offset + data.gaps.length, data.total) : strings.empty;
    dom.previousPage.disabled = appState.lemmaPage === 1;
    dom.nextPage.disabled = appState.lemmaPage === maxPage;
    dom.pageSelect.disabled = maxPage === 1;
    if (dom.pageSelect.options.length !== maxPage) {
      dom.pageSelect.replaceChildren(...Array.from({ length: maxPage }, (_, index) => new Option(index + 1, index + 1)));
    }
    dom.pageSelect.value = String(appState.lemmaPage);
  } catch {
    if (request === appState.listRequest) dom.lemmaRows.replaceChildren(messageRow(strings.failure));
  }
}

export function setPage(page) {
  appState.lemmaPage = page;
  renderLemmas();
}

export function appendRouteLink(parent, id) {
  const route = appState.gapRoutes.get(id);
  if (route && dom.programs.has(route)) parent.append(anchor(programName(route), '#track-' + route, 'log-note'));
}

export function initTasks() {
  for (const [key, button] of dom.programs) {
    button.addEventListener('click', () => chooseProgram(appState.selectedProgram === key ? '' : key));
  }
  dom.mapReset?.addEventListener('click', () => {
    dom.programs.get(appState.selectedProgram)?.focus();
    chooseProgram('');
  });
  for (const panel of document.querySelectorAll('[data-route-panel]')) {
    const content = panel.querySelector('.roadmap-tasks');
    const show = page => loadDisclosure(content, () => loadTaskPage({panel: panel.dataset.routePanel, page}), data => {
      rememberTasks(data.gaps);
      const links = data.gaps.map(gap => {
        const hf = hardFlagSummary(gap);
        const suffix = hf ? ` [${hf.badge}${hf.pendingBadge ? '·' + hf.pendingBadge : ''}: ${hf.reason}]` : '';
        const link = anchor(gap.plain_statement[lang] + suffix, '?lang=' + lang + '&lemma=' + encodeURIComponent(gap.id) + '#roadmap');
        link.dataset.roadmapTask = gap.id;
        return link;
      });
      const previous = element('button', lang === 'zh' ? '上一页' : 'Previous');
      const next = element('button', lang === 'zh' ? '下一页' : 'Next');
      previous.disabled = data.page <= 1;
      next.disabled = data.page * PAGE_SIZE >= data.total;
      previous.onclick = () => show(data.page - 1);
      next.onclick = () => show(data.page + 1);
      content.replaceChildren(...links, previous, next);
      renderMathIn(content, { inlineOnly: true });
    });
    panel.addEventListener('toggle', () => { if (panel.open && !content.hasChildNodes()) show(1); });
  }
  document.getElementById('roadmap')?.addEventListener('click', event => {
    const link = event.target.closest('a[data-roadmap-task]');
    if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    openGap(link.dataset.roadmapTask);
  });
  dom.lemmaDialog?.addEventListener('close', () => { appState.selectedGap = null; });
  dom.previousPage?.addEventListener('click', () => setPage(appState.lemmaPage - 1));
  dom.nextPage?.addEventListener('click', () => setPage(appState.lemmaPage + 1));
  dom.pageSelect?.addEventListener('change', () => setPage(Number(dom.pageSelect.value)));

  const lemmaDisclosure = dom.lemmaSearch?.closest('details');
  lemmaDisclosure?.addEventListener('toggle', () => {
    if (lemmaDisclosure.open && !appState.lemmaListRequested) setPage(1);
  });
  dom.lemmaSearch?.addEventListener('focus', () => { if (!appState.lemmaListRequested) setPage(1); });
  dom.lemmaSearch?.addEventListener('input', () => {
    clearTimeout(appState.lemmaSearchTimer);
    appState.lemmaSearchTimer = setTimeout(() => setPage(1), 250);
  });
  dom.lemmaState?.addEventListener('change', () => setPage(1));
  document.addEventListener('keydown', event => {
    if (event.key !== '/' || event.altKey || event.ctrlKey || event.metaKey ||
        dom.lemmaDialog?.open || dom.lemmaSearch?.disabled || event.target.closest('input, textarea, select, [contenteditable]')) return;
    event.preventDefault();
    dom.lemmaSearch?.focus();
  });
}
