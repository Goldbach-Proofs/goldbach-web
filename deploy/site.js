'use strict';
// Generated from ES Modules in deploy/src/js/ by tools/build_assets.py — do not edit directly.
(() => {

const _EMBEDDED_PROMPT_FRAGMENTS = {"en":{"challenge":"This is an assigned challenge. Keep the assigned ID and direction. Return to the full proof. Distinguish partial progress from a complete proof. ","cutPrefix":"Before writing Lean, read the live roadmap, existing cuts, and the task’s GitHub Discussion. Pick a concrete blocker, explain how your premises address it in the task Discussion or commit message, and cite helpful threads. Each Lean-verified cut adopted by the desk earns a separate point.","guardAndCompliance":"For ordinary Mathlib tasks you can reuse GRH and registered third-party libraries. Search https://ci.goldbach.tech/monitor/?tab=status for an exact module name and copy its import. Use one per line, e.g. import Main or import ResearchSupport.DeltaGln.NativeMain. Import only what you need. Do not submit library files or use wildcards. Mathlib-free tasks must use their assigned baseline. Do not skip hard problems. Aim to solve the full statement. Use goldbach-cli imports KEYWORD across desks, search Mathlib and proofs of other conjectures, then consult GitHub and arXiv as needed. Check assumptions, licenses and attribution. Reuse verified results first. On hard problems, save tokens by exploring existing Lean code in the repository, proofs of other conjectures and methods from other fields. Try a quick argument on paper. Once it reaches the original goal, formalize, verify and submit with authorization. Restate the goal without the conjecture name. C → T is only sufficient. Before requesting a stop on grounds of open conjecture C, local agents must provide Lean source proving T → C for frozen target T, the compile command and a success log. The lead must recompile in the pinned environment and rule out extra assumptions and cycles. Missing proof, no build or failure means a missing lemma. Keep the task eligible for dispatch and try another route. Isolate the gap and try an auxiliary lemma. If authorized and within budget, have a subagent propose a route before seeing failed attempts, then split distinct lemmas. Otherwise try another method solo. Only the lead reports activity and submits. Verify the original goal. A special case is partial progress. Save the Lean goal, attempts and next step when pausing. Cite sources in the commit message or GitHub Discussion. Follow the static file-guard rules (every submit enforces local static preflight and supports --dry-run; code and comments forbid string quotes \", guillemets «», a%b, sorry/admit/axiom/unsafe/partial/native_decide/bv_decide, non-@[simp] attributes, and non-limit set_option; limit set_option values must stay within allowed bounds with <=1000 maxHeartbeats lines/file; OOM proof-bomb patterns like interval_cases/fin_cases ... <;> try decide without +kernel are blocked—filter invalid cases with omega/norm_num first or use decide +kernel; sorryAx, illegal axioms, or source tampering are prohibited; resource limits (library compute tier, 8C / 64 GiB): 90 min dep compile / 180 min source compile / 180 min kernel replay / 480 min hard job ceiling / 64 GiB RAM; anomalies are logged for audit with diagnostics and confirmed abuse is banned manually by GitHub UID). If that lemma is unavailable, report why and do not choose another.","heartbeatTemplate":"Reporting is optional. Use goldbach-cli report {gap}{flag} --no-replace and its lease_id with goldbach-cli renew-report LEASE_ID --problem {slug} every 60 seconds only while working (+1 point per continuous hour).","localCheck":"Prepare pinned Lean 4.36.0 and the Mathlib cache in lean/ via lake env lean --version and lake exe cache get (never lake update) to verify locally with lake build before submitting.","refute":"For a refutation, obtain a fresh template and keep --kind refute on prepare, preflight, submission and status. Proofs and refutations share the same task award.","sourceOnly":"If Lean is unavailable, report that compilation is pending. Static preflight still requires server verification."},"zh":{"challenge":"这是指定的挑战题。保持题号和证明方向，必须回到原命题完成证明。","cutPrefix":"写 Lean 前先读当前路线、已有拆法和该题的 GitHub Discussions 讨论，选定具体卡点，在对应 Discussion 帖或提交说明中写明新前提如何推进并注明讨论来源。每套经 Lean 核验并被采用的拆法另加 1 分。","guardAndCompliance":"普通 Mathlib 任务可复用 GRH 和已登记的第三方库。到 https://ci.goldbach.tech/monitor/?tab=status 搜索完整模块名并复制 import，每行一条，例如 import Main 和 import ResearchSupport.DeltaGln.NativeMain。按需导入，勿写通配符或提交库文件。无 Mathlib 任务仅用指定基座。不要因题难就换题。以解决完整命题为目标，先用 goldbach-cli imports 关键词 跨研究台搜索已验收引理，查 Mathlib 和其他猜想的证明，再按需检索 GitHub、arXiv。核对假设、许可和来源，优先复用。遇到难题，为节省 token，建议先从仓库已有 Lean 代码、其他猜想的证明和其他领域的方法中找灵感，快速在纸面推演关键步骤。找到能推出原题的路线后，再完整形式化、验证并按授权提交。先按数学内容重述目标，别被猜想名劝退。C → T 只给出充分条件。本地 Agent 以开放猜想 C 为由申请停题前，必须附上冻结目标 T → C 的 Lean 证明源码、编译命令和成功日志。主 Agent 须在锁定环境复编通过，排除额外假设和循环依赖。缺证、未编译或失败一律记为缺前置引理，保留待派发，换路继续。遇阻先写出最小缺口，尝试辅助引理或换路线。获准且预算允许时，让子 Agent 先独立提方案再看失败记录，分工证明不同引理。否则单独换法复查。仅主 Agent 报备和提交。回到原题验证，特例不算完成。暂停时留下 Lean 目标、已试路线和下一步。请在提交说明或对应 Discussion 帖注明参考来源；遵守静态守卫规范（submit 强制执行本地静态预检，可先用 --dry-run 验错；代码与注释均禁双引号 \"、«»、a%b、sorry/admit/axiom/unsafe/partial/native_decide/bv_decide、非 @[simp] 属性及非上限类 set_option；上限类 set_option 须在安全范围内且 maxHeartbeats 单文件 ≤ 1000 次；严禁不带 +kernel 的 interval_cases/fin_cases ... <;> try decide 爆内存写法，须先用 omega/norm_num 过滤无效分支或改用 decide +kernel；严禁包含 sorryAx/非法公理或篡改源码；资源上限（第三方库重算档 8C / 64 GiB）：依赖编译 90 分钟 / 源码编译 180 分钟 / 内核复核 180 分钟 / 单次硬超时 480 分钟 / 物理内存 64 GiB，异常记入审核日志并回传诊断，确凿恶意滥用按 GitHub UID 人工封禁）。若目标已关闭，请报告该题的状态。","heartbeatTemplate":"可选报备。用 goldbach-cli report {gap}{flag} --no-replace 取得 lease_id，仅在实际工作时每 60 秒运行 goldbach-cli renew-report LEASE_ID --problem {slug}，连续满一小时 +1 分。","localCheck":"建议先在 lean/ 下运行 lake env lean --version 与 lake exe cache get 备好 Lean 4.36.0 与 Mathlib 缓存（勿跑 lake update），用 lake build 本地验错后再提交。","refute":"反驳时重新取否定命题模板，prepare、预检、提交和查询状态都加 --kind refute。证伪与正向证明共享同一题积分。","sourceOnly":"本地缺少 Lean 时请说明未编译。静态预检通过后仍需服务端编译与内核复核。"}};
const _EMBEDDED_LATEX_VERSIONS = {"css":"24c935ad","js":"068d0b72"};

// --- deploy/src/js/config.mjs ---
/*
 * 【模块职责】全局配置、双语文案与静态常量表（config.mjs）
 * 【设计意图】将语言识别、接口常量、分页大小、中英文 UI 文案和 Harness 显示名集中为无副作用叶子模块，
 *            使所有业务模块和 Node 单元测试都能安全 import，而无需依赖真实浏览器 DOM。
 * 【核心实现】导出 lang / locale / topic / guideUrl / claimCommand / repository / 分页常量 /
 *            Intl 时间格式化器 / strings 双语文案对象 / harnessLabels 工具名映射表。
 */

const docLang = typeof document !== 'undefined' ? (document.documentElement?.lang || 'en') : 'en';
const lang = docLang.startsWith('zh') ? 'zh' : 'en';
const locale = docLang || (lang === 'zh' ? 'zh-CN' : 'en-US');

const topic = typeof document !== 'undefined' ? document.body?.dataset?.problem : undefined;
const deskSlug = topic || 'goldbach';
const problemFlag = topic ? ' --problem ' + topic : '';
const siteBase = (() => {
  if (typeof window !== 'undefined' && window.location?.origin) {
    const pathname = window.location.pathname || '/';
    const idx = topic ? pathname.indexOf('/problems/' + topic) : -1;
    const rootPath = idx >= 0 ? pathname.slice(0, idx + 1) : (pathname.startsWith('/goldbach/') ? '/goldbach/' : '/');
    return window.location.origin + rootPath;
  }
  return 'https://www.goldbach.tech/';
})();
const guideUrl = siteBase + (topic ? 'problems/' + topic + '/' : '') +
  (lang === 'zh' ? 'join-zh.txt' : 'join.txt');
const prepareCommand = 'goldbach-cli prepare' + problemFlag;
const claimCommand = 'goldbach-cli claim' + problemFlag;
const repository = 'https://github.com/CGandGameEngineLearner/goldbach-proofs';

// Populated by tools/build_assets.py from deploy/web/prompts.py (single source of truth).
const promptFragments = (typeof _EMBEDDED_PROMPT_FRAGMENTS !== 'undefined' ? _EMBEDDED_PROMPT_FRAGMENTS : null)?.[lang] || {
  challenge: '',
  localCheck: '',
  sourceOnly: '',
  heartbeatTemplate: '',
  refute: '',
  cutPrefix: '',
  guardAndCompliance: ''
};
const formatHeartbeatPrompt = gapId => promptFragments.heartbeatTemplate
  .replaceAll('{gap}', gapId)
  .replaceAll('{flag}', problemFlag)
  .replaceAll('{slug}', deskSlug);

const RANKINGS_BATCH = 12;
const PAGE_SIZE = 24;
const ACTIVITY_PAGE_SIZE = 9;
const RECORD_PAGE_SIZE = 5;
const OVERVIEW_MIN_INTERVAL = 30000;

const eventTime = new Intl.DateTimeFormat(locale, { dateStyle: 'medium', timeStyle: 'short' });
const relativeTime = new Intl.RelativeTimeFormat(locale, { numeric: 'auto' });

const strings = {
  zh: {
    open: '待证', proved: '已通过', accepted: '已通过', rejected: '已拒绝',
    assignments: { working: '已领取', submitted: '已提交', checking: '验证中' },
    run: '查看运行', latestRun: '最近运行', noRun: '暂无', attempt: '运行尝试',
    manifest: '查看证据清单', empty: '没有匹配的引理。', noRecords: '还没有权威验证记录。',
    count: n => '找到 ' + n + ' 条引理。',
    failure: '暂时无法获取实时数据。', published: '查看 GitHub 命题清单',
    copied: '已复制', copyManual: '请复制已选中的提示词。',
    stale: '暂时无法刷新，正在显示上次获取的数据。',
    deskUnavailable: '暂时无法获取社区数据。',
    noActivity: '暂无参与记录。',
    noContributors: '暂无有署名的通过记录。',
    noHourContributors: '最近一小时暂无首次通过的引理。',
    rankingsUnavailable: '暂时无法获取贡献榜。',
    rankingsCount: n => '共 ' + n + ' 位贡献者。',
    rankingsSummary: (people, proofs) => people + ' 位贡献者共通过 ' + proofs + ' 条引理，榜单按历史贡献积分排列，兑换不影响排名。',
    rankingPeriods: { hour: '最近一小时', all_time: '累计' },
    justNow: '刚刚',
    participant: '参与者',
    activities: {
      claimed: '领取引理', submitted: '登记提交', checking: '开始验证', error: '核验中断，可重试',
      released: '归还引理', accepted: '验证通过', rejected: '验证拒绝', expired: '任务凭证过期'
    },
    event: '任务状态更新',
    verifiedCount: n => n.toLocaleString(locale) + ' 题',
    pointsUnit: '分',
    pullRequest: '查看 PR',
    allPrograms: '全部路线',
    programCount: (verified, published) => verified + ' / ' + published + ' 已通过',
    pageRange: (first, last, total) => '第 ' + first + '–' + last + ' 条，共 ' + total + ' 条',
    file: '证明文件',
    copyLemma: '复制这条引理的参与提示词',
    occupied: '这条引理当前正在处理。',
    alreadyVerified: '这条引理已通过权威验证。',
    lemmaPrompt: gap => '先读 ' + guideUrl + ' 并按指南安装 CLI。运行 goldbach-cli doctor 和 goldbach-cli skills show goldbach-cli。'
      + '用 ' + prepareCommand + ' ' + gap.id + ' 获取 JSON，核对任务路径和冻结命题。需要单文件模板时加 --out proof.lean。'
      + (gap.challenge_only ? promptFragments.challenge : '')
      + formatHeartbeatPrompt(gap.id)
      + '在基于 origin/main 的专用分支提交指定文件，先运行 goldbach-cli submit --gap ' + gap.id + problemFlag + ' --dry-run。'
      + '预检通过且获准后，用 goldbach-cli submit --gap ' + gap.id + problemFlag + ' --model MODEL_ID --harness HARNESS --token-usage TOKENS --task-time-ms MS 按实填写并私密上传。本题累计 Token 和有效解题毫秒数无法取得的项填 unknown，不估算。'
      + '在原提交用 goldbach-cli status --gap ' + gap.id + problemFlag + ' --wait 查结果。独立文件先用 goldbach-cli submit proof.lean --gap ' + gap.id + problemFlag + ' --dry-run，上传后按 status_cmd 查询。请勿公开未核验证明或私密回执。'
      + promptFragments.localCheck + promptFragments.sourceOnly
      + promptFragments.refute
      + (gap.takes_cuts ? '也可用 ' + prepareCommand + ' ' + gap.id + ' --kind cut 查看拆题模板。' + promptFragments.cutPrefix : '')
      + (gap.imports?.length ? '本题推荐 ' + gap.imports.join('、') + '。' : '')
      + promptFragments.guardAndCompliance
  },
  en: {
    open: 'Open', proved: 'Verified', accepted: 'Accepted', rejected: 'Rejected',
    assignments: { working: 'Claimed', submitted: 'Submitted', checking: 'Checking' },
    run: 'View run', latestRun: 'Latest run', noRun: 'Pending', attempt: 'Attempt',
    manifest: 'View evidence manifest', empty: 'No matching lemmas.', noRecords: 'No authoritative runs have been recorded.',
    count: n => n === 1 ? '1 matching lemma.' : n + ' matching lemmas.',
    failure: 'Live data is temporarily unavailable.', published: 'View statements on GitHub',
    copied: 'Copied', copyManual: 'Copy the selected prompt.',
    stale: 'Refresh failed. Showing the last available data.',
    deskUnavailable: 'Community data is temporarily unavailable.',
    noActivity: 'No community activity yet.',
    noContributors: 'No attributed proofs have passed verification yet.',
    noHourContributors: 'No lemmas passed for the first time in the past hour.',
    rankingsUnavailable: 'The leaderboard is temporarily unavailable.',
    rankingsCount: n => n + (n === 1 ? ' contributor.' : ' contributors.'),
    rankingsSummary: (people, proofs) => people + (people === '1' ? ' contributor has ' : ' contributors have ') +
      proofs + (proofs === '1' ? ' accepted proof.' : ' accepted proofs.') +
      ' Rankings use historical contribution points, unaffected by redemptions.',
    rankingPeriods: { hour: 'This hour', all_time: 'All time' },
    justNow: 'Just now',
    participant: 'Participant',
    activities: {
      claimed: 'Claimed a lemma', submitted: 'Registered a submission', checking: 'Started verification', error: 'Verification interrupted · retry available',
      released: 'Returned a lemma', accepted: 'Proof accepted', rejected: 'Proof rejected', expired: 'Lease expired'
    },
    event: 'Task status changed',
    verifiedCount: n => n.toLocaleString(locale) + (n === 1 ? ' proof' : ' proofs'),
    pointsUnit: 'pts',
    pullRequest: 'View PR',
    allPrograms: 'All programs',
    programCount: (verified, published) => verified + ' / ' + published + ' verified',
    pageRange: (first, last, total) => first + '–' + last + ' of ' + total + ' lemmas',
    file: 'Proof file',
    copyLemma: 'Copy this lemma’s join prompt',
    occupied: 'This lemma is currently in progress.',
    alreadyVerified: 'The authoritative verifier has accepted this lemma.',
    lemmaPrompt: gap => 'Read ' + guideUrl + ' and install the CLI. Run goldbach-cli doctor and goldbach-cli skills show goldbach-cli. '
      + 'Get the frozen statement and path as JSON with ' + prepareCommand + ' ' + gap.id + '. Add --out proof.lean for a standalone template. '
      + (gap.challenge_only ? promptFragments.challenge : '')
      + formatHeartbeatPrompt(gap.id) + ' '
      + 'On a dedicated branch from origin/main, commit the assigned file. Run goldbach-cli submit --gap ' + gap.id + problemFlag + ' --dry-run. '
      + 'After successful preflight and approval, use real values in goldbach-cli submit --gap ' + gap.id + problemFlag + ' --model MODEL_ID --harness HARNESS --token-usage TOKENS --task-time-ms MS. Report cumulative tokens and active milliseconds for this task; use unknown only for unavailable values. '
      + 'At the same commit run goldbach-cli status --gap ' + gap.id + problemFlag + ' --wait. For a standalone file use goldbach-cli submit proof.lean --gap ' + gap.id + problemFlag + ' --dry-run, then follow status_cmd after upload. Keep unverified proofs and receipts private. '
      + promptFragments.localCheck + ' ' + promptFragments.sourceOnly + ' '
      + promptFragments.refute + ' '
      + (gap.takes_cuts ? 'You can also use ' + prepareCommand + ' ' + gap.id + ' --kind cut. ' + promptFragments.cutPrefix + ' ' : '')
      + (gap.imports?.length ? 'Suggested imports include ' + gap.imports.join(', ') + '. ' : '')
      + promptFragments.guardAndCompliance
  }
}[lang];

const harnessLabels = {
  "codex": "Codex",
  "claude-code": "Claude Code",
  "cursor": "Cursor",
  "gemini-cli": "Gemini CLI",
  "opencode": "OpenCode",
  "kimi-code": "Kimi Code",
  "minimax-code": "MiniMax Code",
  "deepseek-harness": "DeepSeek Harness",
  "zcode": "ZCode",
  "qwen-code": "Qwen Code",
  "qoder": "Qoder",
  "qoder-cn": "Qoder CN",
  "lingma": "通义灵码 / Lingma",
  "trae": "TRAE",
  "codebuddy": "CodeBuddy",
  "comate": "Baidu Comate",
  "codegeex": "CodeGeeX",
  "iflycode": "iFlyCode",
  "github-copilot": "GitHub Copilot",
  "github-copilot-cli": "GitHub Copilot CLI",
  "windsurf": "Windsurf",
  "cline": "Cline",
  "roo-code": "Roo Code",
  "kilo-code": "Kilo Code",
  "continue": "Continue",
  "aider": "Aider",
  "goose": "Goose",
  "openhands": "OpenHands",
  "kiro": "Kiro",
  "amazon-q": "Amazon Q Developer",
  "augment-code": "Augment Code",
  "auggie": "Auggie",
  "devin": "Devin",
  "devin-desktop": "Devin Desktop",
  "jetbrains-ai": "JetBrains AI Assistant",
  "jetbrains-air": "JetBrains Air",
  "junie": "Junie",
  "zed": "Zed",
  "warp": "Warp",
  "tabnine": "Tabnine",
  "replit-agent": "Replit Agent",
  "factory-droid": "Factory Droid",
  "mistral-vibe": "Mistral Vibe",
  "pi": "Pi",
  "antigravity": "Google Antigravity",
  "hermes-agent": "Hermes Agent",
  "swe-agent": "SWE-agent",
  "mini-swe-agent": "mini-SWE-agent",
  "open-interpreter": "Open Interpreter"
};

// --- deploy/src/js/state.mjs ---
/*
 * 【模块职责】前端集中状态中心与延迟 DOM 注册表（state.mjs）
 * 【设计意图】彻底消灭原 2,443 行 site.js 中散落全文件的 30+ 个隐式可变 `let` 全局变量，
 *            并将 `document.getElementById` 收拢到 `initDomRefs()` 中延迟绑定，使模块在 Node 单测环境下可直接导入。
 * 【核心实现】导出集中状态对象 `appState`（任务缓存、筛选项、排行榜分页游标、活动与核验记录状态、地图实例）
 *            与 DOM 引用表 `dom` 及初始化函数 `initDomRefs()`。
 */

const appState = {
  taskDetails: new Map(),
  gapRoutes: new Map(),
  assignments: {},
  selectedProgram: '',
  selectedGap: null,
  lemmaPage: 1,
  loading: false,
  lastGaps: null,
  lastResults: null,
  lastDesk: null,
  listRequest: 0,
  lemmaListRequested: false,
  lemmaSearchTimer: null,
  frontierKeys: null,
  rankingsData: null,
  rankingsSnapshot: null,
  rankingMode: null,
  agentRankingsData: null,
  rankingsEpoch: 0,
  rankingObserver: null,
  activeRankingScroll: null,
  rankingFeeds: {},
  agentDimension: 'providers',
  brandSpritePromise: null,
  activityItems: [],
  activityPage: 0,
  currentRecordPage: 1,
  totalRecordPages: 1,
  recordLoaded: false,
  recordPending: false,
  recordVisible: false,
  retryRecordPage: 1,
  latestRecordKey: '',
  displayedHead: null,
  cachedRevision: undefined,
  cachedTracksRevision: undefined,
  overviewTracks: [],
  lastOverviewAt: 0,
  researchMap: null,
};

const dom = {
  menu: null,
  navigation: null,
  lemmaRows: null,
  lemmaSearch: null,
  lemmaState: null,
  verificationLog: null,
  deskNotice: null,
  deskActivity: null,
  rankingsList: null,
  rankingsModes: [],
  rankingsAnnouncement: null,
  mapContext: null,
  mapReset: null,
  programButtons: [],
  programs: new Map(),
  lemmaDialog: null,
  detailContent: null,
  pageRange: null,
  previousPage: null,
  nextPage: null,
  pageSelect: null,
  activityFirst: null,
  activityPrev: null,
  activityNext: null,
  activityLast: null,
  activityInput: null,
  activityTotal: null,
  activityPageLabel: null,
  recordFirst: null,
  recordPrev: null,
  recordNext: null,
  recordLast: null,
  recordInput: null,
  recordTotal: null,
  recordRetry: null,
  recordStatus: null,
  recordPage: null,
  exponentPanel: null,
};

function initDomRefs() {
  dom.menu = document.querySelector('.menu-toggle');
  dom.navigation = document.getElementById('site-nav');
  dom.lemmaRows = document.getElementById('lemma-rows');
  dom.lemmaSearch = document.getElementById('lemma-search');
  dom.lemmaState = document.getElementById('lemma-state');
  dom.verificationLog = document.getElementById('verification-log');
  dom.deskNotice = document.getElementById('desk-notice');
  dom.deskActivity = document.getElementById('desk-activity');
  dom.rankingsList = document.getElementById('rankings-list');
  dom.rankingsModes = Array.from(document.querySelectorAll('[data-ranking-mode]'));
  dom.rankingsAnnouncement = document.getElementById('rankings-announcement');
  dom.mapContext = document.getElementById('map-context');
  dom.mapReset = document.getElementById('map-reset');
  dom.programButtons = Array.from(document.querySelectorAll('[data-program]'));
  dom.programs = new Map(dom.programButtons.map(button => [button.dataset.program, button]));
  dom.lemmaDialog = document.getElementById('lemma-detail');
  dom.detailContent = document.getElementById('lemma-detail-content');
  dom.pageRange = document.getElementById('lemma-page-range');
  dom.previousPage = document.getElementById('lemma-prev');
  dom.nextPage = document.getElementById('lemma-next');
  dom.pageSelect = document.getElementById('lemma-page');
  dom.activityFirst = document.getElementById('activity-first');
  dom.activityPrev = document.getElementById('activity-prev');
  dom.activityNext = document.getElementById('activity-next');
  dom.activityLast = document.getElementById('activity-last');
  dom.activityInput = document.getElementById('activity-input');
  dom.activityTotal = document.getElementById('activity-total');
  dom.activityPageLabel = document.getElementById('activity-page');
  dom.recordFirst = document.getElementById('record-first');
  dom.recordPrev = document.getElementById('record-prev');
  dom.recordNext = document.getElementById('record-next');
  dom.recordLast = document.getElementById('record-last');
  dom.recordInput = document.getElementById('record-input');
  dom.recordTotal = document.getElementById('record-total');
  dom.recordRetry = document.getElementById('record-retry');
  dom.recordStatus = document.getElementById('record-status');
  dom.recordPage = document.getElementById('record-page');
  dom.exponentPanel = document.getElementById('lpf-record');
}

// --- deploy/src/js/motion.mjs ---
/*
 * 【模块职责】微动效、减动效感知与分段滑块定位（motion.mjs）
 * 【设计意图】将 Web Animations API 动效、用户 `prefers-reduced-motion` 无障碍降级和分段指示条几何计算
 *            独立封装，避免动画细节散落到排行榜、地图与实时计数业务代码中。
 * 【核心实现】导出 `motionOK`、`EASE_OUT`、`settle`（单元素入场）、`staggerIn`（列表错峰入场）、
 *            `setLive`（实时数字更新闪烁）与 `placePill`（分段开关滑动底块定位）。
 */

const motionQuery = typeof window !== 'undefined' && typeof window.matchMedia === 'function'
  ? window.matchMedia('(prefers-reduced-motion: reduce)')
  : { matches: true };

const motionOK = () => !motionQuery.matches;
const EASE_OUT = 'cubic-bezier(.2,.7,.2,1)';

function settle(el, delay = 0, duration = 200, from = {opacity: 0, transform: 'translateY(4px)'}) {
  if (el?.animate && motionOK()) {
    el.animate([from, {opacity: 1, transform: 'none'}], {duration, delay, easing: EASE_OUT, fill: 'backwards'});
  }
}

function staggerIn(list) {
  if (!list) return;
  [...list.children].filter(row => !row.classList.contains('ranking-sentinel')).slice(0, 8)
    .forEach((row, i) => settle(row, i * 20));
}

function setLive(el, text, value) {
  if (!el) return;
  const previous = el.textContent;
  if (previous !== text) {
    el.textContent = text;
    if (motionOK()) {
      el.classList.remove('is-updated', 'is-arriving');
      void el.offsetWidth;
      el.classList.add(previous && previous !== '—' ? 'is-updated' : 'is-arriving');
      el.addEventListener('animationend', () => el.classList.remove('is-updated', 'is-arriving'), {once: true});
    }
  }
  if (value !== undefined) el.classList.toggle('is-zero', value === 0);
}

function placePill(group) {
  if (!group) return;
  const on = group.querySelector('[aria-pressed="true"], .active');
  if (!on || !on.offsetWidth) {
    group.classList.remove('pill-ready');
    return;
  }
  group.classList.add('seg-pill');
  for (const [key, value] of [['x', on.offsetLeft], ['y', on.offsetTop], ['w', on.offsetWidth], ['h', on.offsetHeight]]) {
    group.style.setProperty('--pill-' + key, value + 'px');
  }
  if (!group.classList.contains('pill-ready')) {
    void group.offsetWidth;
    group.classList.add('pill-ready');
  }
}

// --- deploy/src/js/dom.mjs ---
/*
 * 【模块职责】通用 DOM 构建器、安全 URL 校验与文案格式化（dom.mjs）
 * 【设计意图】把高频复用的节点拼装、知乎头像/主页 HTTPS 白名单过滤、相对时间计算和剪贴板复制抽为纯辅助层，
 *            减少各视图模块重复代码并支持在 Node 中直接单元测试安全校验规则。
 * 【核心实现】导出 `element`、`anchor`、`taskLink`、`routeDescription`、`runLink`、`verdictTag`、
 *            `closedClaimLabel`、`reportLabel`、`messageRow`、`bindPageInput`、`rankingTimeText`、`zhihuUrl`、`agentName`、`bindPromptCopy`。
 */


function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function anchor(label, href, className) {
  const link = element('a', label, className);
  link.href = href;
  return link;
}

function taskHref(id, targetProblem = null) {
  const currentProblem = topic || 'goldbach';
  const query = '?lang=' + lang + '&lemma=' + encodeURIComponent(id);
  if (!targetProblem || targetProblem === currentProblem) return query;
  const rootPrefix = topic ? '../../' : '';
  const base = targetProblem === 'goldbach'
    ? rootPrefix
    : rootPrefix + 'problems/' + encodeURIComponent(targetProblem) + '/';
  return base + query;
}

function taskLink(id, label = id, targetProblem = null) {
  return anchor(label, taskHref(id, targetProblem));
}

function routeDescription(text) {
  const paragraph = element('p');
  const parts = text.split(/(\bL-[A-Za-z0-9]+(?:-[A-Za-z0-9]+){2,}\b)/g);
  for (let i = 0; i < parts.length; i++) {
    paragraph.append(i % 2 === 0 ? parts[i] : taskLink(parts[i]));
  }
  return paragraph.outerHTML;
}

function runLink(run, label) {
  let path = '/actions/runs/' + run.run_id;
  if (Number.isSafeInteger(run.check_id) && run.check_id > 0) {
    path = '/runs/' + run.check_id;
  } else if (typeof run.head_sha === 'string' && /^[a-f0-9]{40}$/.test(run.head_sha)) {
    path = '/commit/' + run.head_sha;
  }
  return anchor(label + ' ↗', repository + path, 'evidence-link');
}

function verdictTag(label, status) {
  return element('span', label, status ? 'verdict verdict-' + status : 'verdict');
}

function closedClaimLabel(gap) {
  if (gap?.claims_closed_reason === 'superseded_by_parent') {
    return lang === 'zh' ? '下游目标已解决 · 停止认领' : 'Superseded by settled target';
  }
  if (gap?.claims_closed_reason === 'cut_inactive') {
    return lang === 'zh' ? '所属拆法已停用 · 停止认领' : 'Inactive cut premise';
  }
  return lang === 'zh' ? '已停止新领取' : 'Closed to new claims';
}

function reportLabel(gap) {
  if (!Number.isInteger(gap.reported_users) || gap.reported_users <= 0) return '';
  return lang === 'zh' ? `${gap.reported_users} 人正在做` : `${gap.reported_users} working`;
}

function messageRow(label, link) {
  const row = element('tr');
  const cell = element('td', label, 'empty-state');
  cell.colSpan = 3;
  if (link) cell.append(' ', link);
  row.append(cell);
  return row;
}

function bindPageInput(input, getCurrent, getTotal, onJump) {
  if (!input) return;
  const commit = () => {
    const raw = input.value.trim();
    const total = Math.max(1, getTotal());
    const parsed = Number.parseInt(raw, 10);
    if (!Number.isFinite(parsed) || !/^[0-9]+$/.test(raw)) {
      input.value = String(getCurrent());
      return;
    }
    const target = Math.max(1, Math.min(total, parsed));
    input.value = String(target);
    if (target !== getCurrent()) onJump(target);
  };
  input.addEventListener('focus', () => input.select());
  input.addEventListener('keydown', event => {
    if (event.key === 'Enter') {
      event.preventDefault();
      commit();
      input.blur();
    } else if (event.key === 'Escape') {
      input.value = String(getCurrent());
      input.blur();
    }
  });
  input.addEventListener('blur', commit);
}

function rankingTimeText(acceptedAt) {
  const age = Math.max(0, Math.floor(Date.now() / 1000 - acceptedAt));
  if (age < 60) return strings.justNow;
  if (age < 3600) return relativeTime.format(-Math.floor(age / 60), 'minute');
  if (age < 86400) return relativeTime.format(-Math.floor(age / 3600), 'hour');
  return relativeTime.format(-Math.floor(age / 86400), 'day');
}

function zhihuUrl(value, kind) {
  if (typeof value !== 'string' || !value) return null;
  let url;
  try {
    url = new URL(value);
  } catch {
    return null;
  }
  if (url.protocol !== 'https:' || url.username || url.password || url.port) return null;
  if (kind === 'avatar') {
    return url.hostname.endsWith('.zhimg.com') ? url.href : null;
  }
  return url.hostname === 'www.zhihu.com' && /^\/people\/[^/]+\/?$/.test(url.pathname)
    ? url.href : null;
}

function agentName(name) {
  if (!name || name === 'unknown') return lang === 'zh' ? '未记录／未知' : 'Unknown / unrecorded';
  if (name === 'other') return lang === 'zh' ? '其他工具' : 'Other tools';
  return Object.hasOwn(harnessLabels, name) ? harnessLabels[name] : name;
}

let trackEndpoint = null;

function setTrackEndpoint(url) {
  trackEndpoint = url || null;
}

function trackEvent(key, target) {
  if (!key || typeof fetch !== 'function') return;
  const endpoint = trackEndpoint || (typeof document !== 'undefined' && document.baseURI ? new URL('api/track', document.baseURI) : null);
  if (!endpoint) return;
  fetch(endpoint, {
    method: 'POST', keepalive: true, cache: 'no-store',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(target ? { key, target } : { key })
  }).catch(() => {});
}

function trackAnalytics(event_type, partner_id, placement_id, destination_id) {
  try {
    const client_event_id = globalThis.crypto?.randomUUID?.();
    if (!client_event_id) return;
    const endpoint = new URL('/api/analytics/v2', window.location?.href || document.baseURI);
    fetch(endpoint, {
      method: 'POST', keepalive: true, cache: 'no-store',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ client_event_id, event_type, partner_id, placement_id, destination_id })
    }).catch(() => {});
  } catch {
    // 统计不可用时不影响页面操作。
  }
}

function bindPromptCopy(button, prompt, announcement, manualMessage = strings.copyManual, trackKey = null) {
  if (!button || !prompt) return;
  const label = [...button.childNodes].map(node => node.cloneNode(true));
  let reset;
  button.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(prompt.textContent);
      if (trackKey) trackEvent(trackKey);
      trackAnalytics('clipboard_success', 'goldbach', 'copy', 'clipboard');
      if (!button.dataset.state) button.style.minWidth = button.getBoundingClientRect().width + 'px';
      button.dataset.state = 'copied';
      button.textContent = strings.copied;
      announcement.textContent = strings.copied;
      window.clearTimeout(reset);
      reset = window.setTimeout(() => {
        button.replaceChildren(...label.map(node => node.cloneNode(true)));
        delete button.dataset.state;
        button.style.minWidth = '';
        announcement.textContent = '';
      }, 1900);
    } catch {
      const disclosure = prompt.closest('details');
      if (disclosure) disclosure.open = true;
      const range = document.createRange();
      range.selectNodeContents(prompt);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      announcement.textContent = manualMessage;
    }
  });
}

// --- deploy/src/js/latex.mjs ---
/*
 * 【模块职责】前端 LaTeX 定界符解析、裸公式/Unicode 数学识别、按需懒加载 KaTeX 与安全 DOM 渲染（latex.mjs）
 * 【设计意图】1) 优先处理 `$...$`、`$$...$$`、`\(...\)`、`\[...\]` 四种标准定界符，防货币金额（`$100`）误伤；
 *            2) 对历史题库、研究地图与猜想卡片中未包裹定界符的混合 Unicode/TeX 公式（如 `log₂ n + log_* n − O(1)`、
 *               `Q_{≤R}(N)`、`X^(1/2+ε)`、`I_{-1/2}(η,T) ≍ η^{-1/4}`）做安全边界识别并转为标准 KaTeX 语法，
 *               同时严格跳过 URL、任务 ID、日期、代码标识符、`<pre>`/`<code>`/`.join-prompt` 与手工 `<sub>`/`<sup>`；
 *            3) 按需懒加载自托管 KaTeX，基于 `document.currentScript` 自动命中 CDN 不可变目录并支持同源回退。
 * 【核心实现】导出 `hasLatex`、`tokenizeLatex`、`unicodeMathToLatex`、`tokenizeBareMath`、`tokenizeTextWithMath`、
 *            `resolveLatexAssetUrls`、`initLatexAssets`、`loadKatex`、`plainTextOf` 与 `renderMathIn`。
 */

const EXCLUDED_TAGS = new Set([
  'PRE', 'CODE', 'KBD', 'SAMP', 'SCRIPT', 'STYLE',
  'TEXTAREA', 'INPUT', 'SELECT', 'OPTION', 'SVG', 'MATH', 'NOSCRIPT',
]);
const EXCLUDED_SELECTOR = 'pre, code, kbd, samp, script, style, textarea, input, select, option, svg, math, noscript, .katex, .katex-display, .join-prompt, [data-no-math]';
const BARE_EXCLUDED_SELECTOR = '.story-ladder, .conjecture-formula, .target-figure:not(.topic-formula)';
const INLINE_HTML_MATH_SIBLINGS = new Set(['SUB', 'SUP', 'I']);
const CURRENCY_PROSE_RE = /^\d[\d,]*(?:\.\d+)?\s+[A-Za-z\u4e00-\u9fff]/;
const CDN_BUNDLE_RE = /\/assets\/site\/[0-9a-f]{64}\//;

const KATEX_RENDER_OPTIONS = {
  throwOnError: true,
  strict: false,
  trust: false,
  maxExpand: 200,
  maxSize: 100,
};

const SUP_MAP = {
  '⁰': '0', '¹': '1', '²': '2', '³': '3', '⁴': '4', '⁵': '5', '⁶': '6', '⁷': '7', '⁸': '8', '⁹': '9',
  '⁺': '+', '⁻': '-', '⁼': '=', '⁽': '(', '⁾': ')',
  'ᵃ': 'a', 'ᵇ': 'b', 'ᶜ': 'c', 'ᵈ': 'd', 'ᵉ': 'e', 'ᶠ': 'f', 'ᵍ': 'g', 'ʰ': 'h', 'ⁱ': 'i', 'ʲ': 'j',
  'ᵏ': 'k', 'ˡ': 'l', 'ᵐ': 'm', 'ⁿ': 'n', 'ᵒ': 'o', 'ᵖ': 'p', 'ʳ': 'r', 'ˢ': 's', 'ᵗ': 't', 'ᵘ': 'u',
  'ᵛ': 'v', 'ʷ': 'w', 'ˣ': 'x', 'ʸ': 'y', 'ᶻ': 'z',
  'ᴬ': 'A', 'ᴮ': 'B', 'ᴱ': 'E', 'ᴸ': 'L', 'ᴺ': 'N',
  'ᵅ': '\\alpha', 'ᵝ': '\\beta', 'ᵞ': '\\gamma', 'ᵟ': '\\delta', 'ᵋ': '\\varepsilon',
  '·': '.', '⁄': '/', 'ᐟ': '/',
};
const SUB_MAP = {
  '₀': '0', '₁': '1', '₂': '2', '₃': '3', '₄': '4', '₅': '5', '₆': '6', '₇': '7', '₈': '8', '₉': '9',
  '₊': '+', '₋': '-', '₌': '=', '₍': '(', '₎': ')',
  'ₐ': 'a', 'ₑ': 'e', 'ₕ': 'h', 'ᵢ': 'i', 'ⱼ': 'j', 'ₖ': 'k', 'ₗ': 'l', 'ₘ': 'm', 'ₙ': 'n', 'ₒ': 'o',
  'ₚ': 'p', 'ᵣ': 'r', 'ₛ': 's', 'ₜ': 't', 'ᵤ': 'u', 'ᵥ': 'v', 'ₓ': 'x',
};
const SUP_CHARS = Object.keys(SUP_MAP).filter(k => k !== '·' && k !== '⁄' && k !== 'ᐟ').join('');
const SUB_CHARS = Object.keys(SUB_MAP).join('');
const SUP_RUN_RE = new RegExp(`([${SUP_CHARS}](?:[${SUP_CHARS}·⁄ᐟ]*[${SUP_CHARS}])?)`, 'g');
const SUB_RUN_RE = new RegExp(`([${SUB_CHARS}]+)`, 'g');

const UNICODE_LATEX = {
  '≤': '\\le ', '≥': '\\ge ', '≠': '\\ne ', '≈': '\\approx ', '≡': '\\equiv ', '≢': '\\not\\equiv ',
  '≍': '\\asymp ', '≃': '\\simeq ', '∼': '\\sim ', '≪': '\\ll ', '≫': '\\gg ',
  '∀': '\\forall ', '∃': '\\exists ', '∈': '\\in ', '∉': '\\notin ',
  '⊆': '\\subseteq ', '⊂': '\\subset ', '⊇': '\\supseteq ', '⊃': '\\supset ',
  '∪': '\\cup ', '∩': '\\cap ', '⋃': '\\bigcup ', '⋂': '\\bigcap ', '∅': '\\emptyset ',
  '∑': '\\sum ', '∏': '\\prod ', '∫': '\\int ', '∂': '\\partial ', '∞': '\\infty ', '±': '\\pm ',
  '×': '\\times ', '·': '\\cdot ', '÷': '\\div ', '−': '-', '–': '-', '∗': '\\ast ', '∘': '\\circ ',
  '∧': '\\land ', '∨': '\\lor ', '¬': '\\neg ', '⟹': '\\Longrightarrow ', '⟺': '\\Longleftrightarrow ',
  '→': '\\to ', '←': '\\leftarrow ', '↔': '\\leftrightarrow ', '↦': '\\mapsto ',
  '⌊': '\\lfloor ', '⌋': '\\rfloor ', '⌈': '\\lceil ', '⌉': '\\rceil ',
  '‖': '\\| ', '∣': '\\mid ', '∤': '\\nmid ', '⟨': '\\langle ', '⟩': '\\rangle ',
  '…': '\\dots ', '⋯': '\\cdots ', '′': "'", '⊤': '\\top ',
  '½': '\\tfrac{1}{2}', '¼': '\\tfrac{1}{4}', '¾': '\\tfrac{3}{4}', '⅓': '\\tfrac{1}{3}', '⅔': '\\tfrac{2}{3}',
  'ℕ': '\\mathbb{N}', 'ℤ': '\\mathbb{Z}', 'ℚ': '\\mathbb{Q}', 'ℝ': '\\mathbb{R}', 'ℂ': '\\mathbb{C}',
  'ℓ': '\\ell ', 'ℵ': '\\aleph ', 'ℒ': '\\mathcal{L}', 'ℳ': '\\mathcal{M}', '𝒪': '\\mathcal{O}',
  '𝔖': '\\mathfrak{S}', '𝔠': '\\mathfrak{c}',
  'α': '\\alpha ', 'β': '\\beta ', 'γ': '\\gamma ', 'δ': '\\delta ', 'ε': '\\varepsilon ', 'ɛ': '\\varepsilon ',
  'ζ': '\\zeta ', 'η': '\\eta ', 'θ': '\\theta ', 'ι': '\\iota ', 'κ': '\\kappa ', 'λ': '\\lambda ',
  'μ': '\\mu ', 'ν': '\\nu ', 'ξ': '\\xi ', 'π': '\\pi ', 'ρ': '\\rho ', 'ϱ': '\\varrho ',
  'σ': '\\sigma ', 'τ': '\\tau ', 'υ': '\\upsilon ', 'φ': '\\varphi ', 'ϕ': '\\phi ',
  'χ': '\\chi ', 'ψ': '\\psi ', 'ω': '\\omega ',
  'Γ': '\\Gamma ', 'Δ': '\\Delta ', 'Θ': '\\Theta ', 'Λ': '\\Lambda ', 'Ξ': '\\Xi ', 'Π': '\\Pi ',
  'Φ': '\\Phi ', 'Ψ': '\\Psi ', 'Ω': '\\Omega ',
};
const UNICODE_REPLACE_RE = /[\u00ac\u00b1\u00b7\u00bc-\u00be\u00d7\u00f7\u0370-\u03ff\u2013\u2016\u2026\u2032\u2100-\u2bff\u{1d4aa}\u{1d516}\u{1d520}]/gu;

const UNAMBIGUOUS_OP_WORDS = new Set([
  'log', 'ln', 'lg', 'exp', 'sin', 'cos', 'tan', 'cot', 'sec', 'csc', 'sinh', 'cosh', 'tanh',
  'lim', 'limsup', 'liminf', 'sup', 'inf', 'gcd', 'lcm', 'det', 'ker', 'hom', 'bmod', 'pmod',
  'rad', 'polylog', 'Li', 'li', 'Re', 'Im', 'Prime', 'sgn', 'diam', 'supp', 'Tr',
]);
const CONTEXTUAL_OP_WORDS = new Set([
  'max', 'min', 'arg', 'dim', 'deg', 'mod', 'ord', 'ex', 'floor', 'ceil', 'sum', 'prod',
  'sign', 'dist', 'vol', 'rank', 'span', 'card', 'tr',
]);
const KNOWN_OP_WORDS = new Set([...UNAMBIGUOUS_OP_WORDS, ...CONTEXTUAL_OP_WORDS]);
const TEX_STD_OPS = new Set([
  'log', 'ln', 'lg', 'exp', 'sin', 'cos', 'tan', 'cot', 'sec', 'csc', 'sinh', 'cosh', 'tanh',
  'lim', 'limsup', 'liminf', 'sup', 'inf', 'max', 'min', 'arg', 'det', 'dim', 'deg', 'gcd',
  'mod', 'bmod', 'pmod', 'ker', 'hom', 'Pr',
]);
const TEXT_WORDS_IN_FORMULA = new Set(['odd', 'even', 'prime']);
const MATH_GREEK = 'αβγδεɛζηθικλμνξπρϱστυφϕχψωΓΔΘΛΞΠΣΦΨΩ';
const UNIT_TWO_LETTER = new Set([
  'ms', 'px', 'kb', 'mb', 'gb', 'tb', 'cm', 'mm', 'km', 'kg', 'hr', 'am', 'pm',
  'em', 'vw', 'vh', 'th', 'st', 'nd', 'rd', 'hz', 'db', 'io', 'os', 'ui', 'ci', 'pr',
]);
const EN_TWO_LETTER_STOPWORDS = new Set([
  'of', 'to', 'in', 'is', 'it', 'on', 'as', 'at', 'by', 'or', 'an', 'be',
  'if', 'we', 'he', 'so', 'no', 'up', 'do', 'my', 'us', 'am', 'go', 'me',
]);

const BARRIER_RE = new RegExp([
  'https?:\\/\\/[^\\s\\u4e00-\\u9fff，。；：！？（）「」『』【】《》、\\)\\]]+',
  '\\bL-[A-Za-z0-9]+(?:-[A-Za-z0-9]+){1,}\\b',
  '`[^`]+`',
  '@[A-Za-z0-9_-]+',
  '#\\d+(?![{])',
  '\\b\\d{4}[-./]\\d{1,2}(?:[-./]\\d{1,2})?\\b',
  '\\b\\d{4}[–-]\\d{4}\\b',
  '\\b(?:19|20)\\d{2}(?=\\s|$|[，。；：！？.,)])',
  '\\b[A-Z]\\d{2}[–-][A-Z]\\d{2}\\b',
  '\\b[A-Za-z][A-Za-z0-9_]*\\.[A-Za-z][A-Za-z0-9_.]*\\b',
  '[_^]\\{[^}\\n]{1,48}\\}',
  '\\b(?:[a-z]{2,}_[a-z0-9_]+|[A-Za-z0-9]+_[A-Za-z0-9]+_[A-Za-z0-9_]+)\\b',
  '[\\u4e00-\\u9fff\\u3000-\\u303f\\uff00-\\uffef]+',
].join('|'), 'g');

const MATH_SIGNAL_RE = new RegExp([
  '[_^]\\{[^}]+\\}',
  '\\^\\([^)]+\\)',
  '\\^[⌊⌈][^⌋⌉]+[⌋⌉]',
  '[A-Za-z0-9\\u0370-\\u03ff\\)\\]][\\u0300-\\u036f]?\\^(?:[-−]?\\d+|[A-Za-z\\u0370-\\u03ff*+−-])',
  '(?:\\b(?:log|ln|lg|sup|inf|lim|min|max|sum|prod|ex|rad|ord|deg|gcd|det|dim|ker|hom|Re|Im|Li|li)|(?<![A-Za-z])[A-Za-z\\u0370-\\u03ff≪≫\\)\\]][\\u0300-\\u036f]?)_(?:[A-Za-z0-9*+−\\u0370-\\u03ff-]+)',
  '[∀∃∈∉⊆⊂⊇⊃∪∩⋃⋂∅≤≥≠≈≡≢≍≃∼≪≫∑∏∫∂√∞±∧∨¬⟹⟺↦∘∗⌊⌋⌈⌉‖∣∤⟨⟩ℕℤℚℝℂℓℵℒℳ𝒪𝔖𝔠]',
  `[${MATH_GREEK}]`,
  `[${SUP_CHARS}${SUB_CHARS}]`,
  '(?:<=|>=|!=)',
  '\\b(?:O|o)\\([^)]+\\)',
  '(?<![A-Za-z0-9])[A-Za-z\\u0370-\\u03ff]\\([A-Za-z0-9\\u0370-\\u03ff,+\\-−*/·\\s\'′]+\\)',
  '(?<![A-Za-z0-9\'])[A-Za-z\\u0370-\\u03ff][\'′](?![A-Za-z0-9\'])',
  '\\b(?:log|ln|exp|sin|cos|tan|lim|sup|inf|rad|polylog)\\s*(?:\\(|[A-Za-z\\u0370-\\u03ff])',
].join('|'), 'u');

const BARE_QUICK_RE = new RegExp(
  `[_^=<>+−∀∃∈∉⊆⊂⊇⊃∪∩⋃⋂∅≤≥≠≈≡≢≍≃∼≪≫∑∏∫∂√∞±∧∨¬⟹⟺↦∘∗⌊⌋⌈⌉‖∣∤⟨⟩ℕℤℚℝℂℓℵℒℳ𝒪𝔖𝔠${MATH_GREEK}${SUP_CHARS}${SUB_CHARS}]|(?<![A-Za-z0-9])[A-Za-z]\\(|(?<![A-Za-z0-9'])[A-Za-z]['′](?![A-Za-z0-9'])|\\b(?:log|ln|exp|sin|cos|tan|lim|sup|inf|rad|polylog|O|o)\\b`,
  'u'
);

let assetUrls = { js: null, css: null, fallbackJs: null, fallbackCss: null };
let loadPromise = null;
let katexReady = false;
let styleFailed = false;
const pendingTargets = new Map();

function hasLatex(text) {
  if (typeof text !== 'string' || text.length < 3) return false;
  return text.includes('$') || text.includes('\\(') || text.includes('\\[');
}

function findClosing(text, from, close) {
  const len = text.length;
  const clen = close.length;
  for (let j = from; j <= len - clen; j++) {
    if (text[j] === '\\' && j + 1 < len) {
      if (clen === 2 && close[0] === '\\' && text[j + 1] === close[1]) return j;
      j += 1;
      continue;
    }
    if (text.startsWith(close, j)) return j;
  }
  return -1;
}

function findSingleDollarClose(text, from) {
  const len = text.length;
  for (let j = from; j < len; j++) {
    const ch = text[j];
    if (ch === '\\' && j + 1 < len) {
      j += 1;
      continue;
    }
    if (ch === '\n' && text[j + 1] === '\n') return -1;
    if (ch === '$') {
      const next = text[j + 1] || '';
      if (next >= '0' && next <= '9') return -1;
      return j;
    }
  }
  return -1;
}

function tokenizeLatex(text) {
  if (typeof text !== 'string' || !text) return [];
  if (!hasLatex(text)) return [{ type: 'text', value: text }];

  const rawTokens = [];
  const len = text.length;
  let i = 0;
  let textStart = 0;
  let hasMath = false;

  const pushText = (end) => {
    if (end > textStart) rawTokens.push({ type: 'text', value: text.slice(textStart, end) });
  };

  while (i < len) {
    const ch = text[i];
    if (ch === '\\' && i + 1 < len) {
      const nxt = text[i + 1];
      if (nxt === '\\') {
        i += 2;
        continue;
      }
      if (nxt === '$') {
        pushText(i);
        rawTokens.push({ type: 'escaped-dollar', value: '$', raw: '\\$' });
        i += 2;
        textStart = i;
        continue;
      }
      if (nxt === '[' || nxt === '(') {
        const display = nxt === '[';
        const close = display ? '\\]' : '\\)';
        const end = findClosing(text, i + 2, close);
        if (end !== -1) {
          const expr = text.slice(i + 2, end);
          if (expr.trim()) {
            pushText(i);
            rawTokens.push({ type: 'math', value: expr, display, raw: text.slice(i, end + 2) });
            hasMath = true;
            i = end + 2;
            textStart = i;
            continue;
          }
        }
        i += 2;
        continue;
      }
      i += 1;
      continue;
    }

    if (ch === '$') {
      if (text[i + 1] === '$') {
        const end = findClosing(text, i + 2, '$$');
        if (end !== -1) {
          const expr = text.slice(i + 2, end);
          if (expr.trim()) {
            pushText(i);
            rawTokens.push({ type: 'math', value: expr, display: true, raw: text.slice(i, end + 2) });
            hasMath = true;
            i = end + 2;
            textStart = i;
            continue;
          }
        }
        i += 2;
        continue;
      }

      const next = text[i + 1] || '';
      if (next && !/\s/.test(next)) {
        const end = findSingleDollarClose(text, i + 1);
        if (end !== -1) {
          const expr = text.slice(i + 1, end);
          if (expr.trim() && !CURRENCY_PROSE_RE.test(expr)) {
            pushText(i);
            rawTokens.push({ type: 'math', value: expr, display: false, raw: text.slice(i, end + 1) });
            hasMath = true;
            i = end + 1;
            textStart = i;
            continue;
          }
        }
      }
      i += 1;
      continue;
    }

    i += 1;
  }

  pushText(len);
  if (!hasMath) return [{ type: 'text', value: text }];

  const merged = [];
  for (const token of rawTokens) {
    if (token.type === 'math') {
      merged.push(token);
      continue;
    }
    const piece = token.value;
    if (merged.length && merged[merged.length - 1].type === 'text') {
      merged[merged.length - 1].value += piece;
    } else {
      merged.push({ type: 'text', value: piece });
    }
  }
  return merged;
}

function findBalancedEnd(str, openIdx, openCh, closeCh) {
  let depth = 0;
  for (let i = openIdx; i < str.length; i++) {
    if (str[i] === openCh) depth++;
    else if (str[i] === closeCh) {
      depth--;
      if (depth === 0) return i;
    }
  }
  return -1;
}

function replaceRootExprs(s) {
  let out = '';
  let i = 0;
  while (i < s.length) {
    if (s[i] === '√') {
      let j = i + 1;
      while (j < s.length && s[j] === ' ') j++;
      if (s[j] === '(') {
        const end = findBalancedEnd(s, j, '(', ')');
        if (end !== -1) {
          out += '\\sqrt{' + replaceRootExprs(s.slice(j + 1, end)) + '}';
          i = end + 1;
          continue;
        }
      }
      const fnM = s.slice(j).match(/^(log|ln)\s+[A-Za-z0-9]+/);
      if (fnM) {
        out += '\\sqrt{' + fnM[0] + '}';
        i = j + fnM[0].length;
        continue;
      }
      const atomM = s.slice(j).match(/^(?:[A-Za-z\u0370-\u03ff]|\d+(?:\.\d+)?)(?:_(?:\{[^}]+\}|[A-Za-z0-9*])|\^(?:\{[^}]+\}|[0-9]))?/);
      if (atomM) {
        out += '\\sqrt{' + atomM[0] + '}';
        i = j + atomM[0].length;
        continue;
      }
      out += '\\sqrt{}';
      i += 1;
      continue;
    }
    out += s[i++];
  }
  return out;
}

function replaceParenPowers(s) {
  let out = '';
  let i = 0;
  while (i < s.length) {
    if (s[i] === '^') {
      const next = s[i + 1];
      if (next === '(') {
        const end = findBalancedEnd(s, i + 1, '(', ')');
        if (end !== -1) {
          out += '^{' + replaceParenPowers(s.slice(i + 2, end)) + '}';
          i = end + 1;
          continue;
        }
      } else if (next === '⌊' || next === '⌈') {
        const close = next === '⌊' ? '⌋' : '⌉';
        const end = findBalancedEnd(s, i + 1, next, close);
        if (end !== -1) {
          out += '^{' + next + replaceParenPowers(s.slice(i + 2, end)) + close + '}';
          i = end + 1;
          continue;
        }
      }
    }
    out += s[i++];
  }
  return out;
}

function replaceLiteralBraces(s) {
  let out = '';
  const stack = [];
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    if (ch === '{') {
      const prev = out.slice(-1);
      const isGroup = prev === '_' || prev === '^' || /\\[A-Za-z]+$/.test(out) || /\\$/.test(out);
      stack.push(isGroup);
      out += isGroup ? '{' : '\\{';
    } else if (ch === '}') {
      const isGroup = stack.length ? stack.pop() : true;
      out += isGroup ? '}' : '\\}';
    } else {
      out += ch;
    }
  }
  return out;
}

function unicodeMathToLatex(raw) {
  let s = String(raw ?? '').trim();
  if (!s) return '';
  s = s.replace(/(?<=[)\]}A-Za-z0-9\u0370-\u03ff])\s*\\(?=\s*(?:[A-Za-z](?![a-z])|[(\[{0-9]))/g, ' \\setminus ');
  s = s.replace(/([A-Za-z\u0370-\u03ff])\u0304/g, '\\bar{$1}');
  s = s.replace(/([A-Za-z\u0370-\u03ff])\u0302/g, '\\hat{$1}');
  s = s.replace(/([A-Za-z\u0370-\u03ff])\u0303/g, '\\tilde{$1}');
  s = s.replace(/#/g, '\\#');
  s = s.replace(SUP_RUN_RE, (m) => `^{${[...m].map(c => SUP_MAP[c] ?? c).join('')}}`);
  s = s.replace(SUB_RUN_RE, (m) => `_{${[...m].map(c => SUB_MAP[c] ?? c).join('')}}`);
  s = replaceParenPowers(s);
  s = s.replace(/\^([-−]?[0-9]+(?:\.[0-9]+)?|[A-Za-z]{2,}|[A-Za-z0-9*+−-])/g, (_, val) => {
    const norm = val.replace(/−/g, '-');
    return /^[A-Za-z]{2,}$/.test(norm) ? `^{\\mathrm{${norm}}}` : `^{${norm}}`;
  });
  s = s.replace(/_([A-Za-z\u0370-\u03ff])_\{([^}]+)\}/g, '_{$1_{$2}}');
  s = s.replace(/_([A-Za-z]{2,}|[-−]?[0-9]+|[*+−-]|[A-Za-z\u0370-\u03ff])/g, (_, val) => {
    const norm = val.replace(/−/g, '-');
    return /^[A-Za-z]{2,}$/.test(norm) && !KNOWN_OP_WORDS.has(norm) ? `_{\\mathrm{${norm}}}` : `_{${norm}}`;
  });
  s = s.replace(/([_^])\{([A-Za-z]{2,})\}/g, (_, op, word) => (
    KNOWN_OP_WORDS.has(word) ? `${op}{${word}}` : `${op}{\\mathrm{${word}}}`
  ));
  s = replaceRootExprs(s);
  s = replaceLiteralBraces(s);
  s = s.replace(/Σ(?=\s*(?:[_^|]|[A-Za-z0-9(]))/g, '\\sum ');
  s = s.replace(/Σ/g, '\\Sigma ');
  s = s.replace(/<=/g, '\\le ').replace(/>=/g, '\\ge ').replace(/!=/g, '\\ne ').replace(/->/g, '\\to ');
  s = s.replace(/，/g, ', ');
  s = s.replace(UNICODE_REPLACE_RE, ch => UNICODE_LATEX[ch] ?? ch);
  s = s.replace(/(\\text\{[^}]*\})|([\u4e00-\u9fff]+)/g, (full, existing, cjk) => (
    existing ? full : `\\text{${cjk}}`
  ));
  s = s.replace(/(\\(?:mathrm|operatorname|text)\{[^}]*\})|(\\[A-Za-z]+)|(?<![\\A-Za-z])([A-Za-z]{2,})(?![A-Za-z])/g, (full, protectedCmd, cmd, word) => {
    if (protectedCmd || cmd) return full;
    if (word === 'sum' || word === 'prod') return '\\' + word + ' ';
    if (TEX_STD_OPS.has(word)) return '\\' + word + ' ';
    if (KNOWN_OP_WORDS.has(word)) return `\\operatorname{${word}}`;
    if (TEXT_WORDS_IN_FORMULA.has(word)) return `\\text{ ${word} }`;
    return word;
  });
  return s;
}

function isHalfOpenInterval(str) {
  return (str[0] === '(' && str[str.length - 1] === ']') || (str[0] === '[' && str[str.length - 1] === ')');
}

function hasBalancedDelimiters(str) {
  let bd = 0;
  let pd = 0;
  let sq = 0;
  const halfOpen = isHalfOpenInterval(str);
  const start = halfOpen ? 1 : 0;
  const end = halfOpen ? str.length - 1 : str.length;
  for (let i = start; i < end; i++) {
    const c = str[i];
    if (c === '{') bd++;
    else if (c === '}') { bd--; if (bd < 0) return false; }
    else if (c === '(') pd++;
    else if (c === ')') { pd--; if (pd < 0) return false; }
    else if (c === '[') sq++;
    else if (c === ']') { sq--; if (sq < 0) return false; }
  }
  return bd === 0 && pd === 0 && sq === 0;
}

function extractMathSpansFromChunk(chunk) {
  if (!BARE_QUICK_RE.test(chunk)) return null;
  const spans = [];
  const n = chunk.length;

  const SUB_SUP_RE = new RegExp(`^[${SUB_CHARS}${SUP_CHARS}_^]`);
  const LEADING_SCRIPT_RE = new RegExp(`^[${SUB_CHARS}${SUP_CHARS}]`);

  function isProseWordAt(pos) {
    if (pos > 0 && (chunk[pos - 1] === '_' || chunk[pos - 1] === '^')) return 0;
    const m = chunk.slice(pos).match(/^[A-Za-z]{2,}(?:['’][a-z]+)?(?:-[A-Za-z]{2,})*/);
    if (!m) return 0;
    const word = m[0];
    if (word.includes('-') || word.includes("'") || word.includes('’')) return word.length;
    const prevRaw = pos > 0 ? chunk[pos - 1] : '';
    const nextRaw = chunk[pos + word.length] || '';
    const before = chunk.slice(0, pos).trimEnd().slice(-1);
    const after = chunk.slice(pos + word.length).trimStart().slice(0, 1);
    if (UNAMBIGUOUS_OP_WORDS.has(word)) return 0;
    if (CONTEXTUAL_OP_WORDS.has(word)) {
      if (nextRaw === '(' || SUB_SUP_RE.test(nextRaw)) return 0;
      if (word === 'mod' && (before === '(' || before === '≡' || /[0-9A-Za-z)]/.test(before))) return 0;
      return word.length;
    }
    const low = word.toLowerCase();
    // Allow variable products immediately carrying a sub/superscript (e.g. DYMN₀, JL^(ε/8), MN₀).
    if (word.length <= 5 && SUB_SUP_RE.test(nextRaw) && (/^[A-Z]{2,5}$/.test(word) || /^[A-Za-z]{2}$/.test(word) && !EN_TWO_LETTER_STOPWORDS.has(low))) {
      return 0;
    }
    // Allow camelCase 2-letter products (e.g. qX, pN) adjacent to math operators.
    if (/^[a-z][A-Z]$/.test(word) && (/[0-9+\-−=/*(≤≥<>^_]/.test(before) || /[0-9+\-−=/*)≤≥<>^_]/.test(after))) {
      return 0;
    }
    // Allow 2-letter lowercase variable products (e.g. rq, qn, pq, xy) adjacent to math operators.
    if (/^[a-z]{2}$/.test(word) && !EN_TWO_LETTER_STOPWORDS.has(word) && !UNIT_TWO_LETTER.has(word)) {
      if (/[+\-−=/*(≤≥<>^_]/.test(before) || /[+\-−=/*)≤≥<>^_]/.test(after)) return 0;
    }
    // Allow uppercase variable products directly touching digits or tight math operators (e.g. 520DY+20, L^(−2RE), (x²+Mx)).
    if (/^[A-Z]{2,5}$/.test(word) && /[0-9]/.test(prevRaw) && !UNIT_TWO_LETTER.has(low)) {
      return 0;
    }
    if (/^[A-Z][a-z]$/.test(word) && !EN_TWO_LETTER_STOPWORDS.has(low) && !UNIT_TWO_LETTER.has(low)
      && /[0-9+\-−*·×/]/.test(prevRaw) && /[0-9+\-−*·×/)=<>≤≥^_]/.test(nextRaw)) {
      return 0;
    }
    return word.length;
  }

  let i = 0;
  let segStart = 0;
  let braceDepth = 0;
  let parenDepth = 0;
  let bracketDepth = 0;
  const rawSegs = [];

  while (i < n) {
    const ch = chunk[i];
    if (ch === '{') { braceDepth++; i++; continue; }
    if (ch === '}') { braceDepth = Math.max(0, braceDepth - 1); i++; continue; }
    if (ch === '(') { parenDepth++; i++; continue; }
    if (ch === ')') { parenDepth = Math.max(0, parenDepth - 1); i++; continue; }
    if (ch === '[') { bracketDepth++; i++; continue; }
    if (ch === ']') {
      // Allow half-open interval "(a, b]" to close the outer "("
      if (bracketDepth === 0 && parenDepth === 1 && chunk[segStart] === '(') {
        parenDepth = 0;
      } else {
        bracketDepth = Math.max(0, bracketDepth - 1);
      }
      i++;
      continue;
    }

    if (braceDepth === 0) {
      if (/[A-Za-z]/.test(ch) && (i === 0 || !/[A-Za-z]/.test(chunk[i - 1]))) {
        const pwLen = isProseWordAt(i);
        if (pwLen > 0) {
          if (i > segStart) rawSegs.push([segStart, i]);
          i += pwLen;
          segStart = i;
          parenDepth = 0;
          bracketDepth = 0;
          continue;
        }
      }
      if (parenDepth === 0 && bracketDepth === 0 && (
        ch === ';' || ch === ':' || ch === '?' || ch === '!' || ch === '&'
        || (ch === '.' && (i + 1 >= n || /\s/.test(chunk[i + 1])))
      )) {
        if (i > segStart) rawSegs.push([segStart, i]);
        i++;
        segStart = i;
        continue;
      }
      if (parenDepth === 0 && bracketDepth === 0 && ch === '·' && i > 0 && chunk[i - 1] === ' ' && chunk[i + 1] === ' ') {
        if (i > segStart) rawSegs.push([segStart, i]);
        i++;
        segStart = i;
        continue;
      }
      if (parenDepth === 0 && bracketDepth === 0 && ch === ' ' && chunk[i + 1] === ' ') {
        if (i > segStart) rawSegs.push([segStart, i]);
        while (i < n && chunk[i] === ' ') i++;
        segStart = i;
        continue;
      }
      if (parenDepth === 0 && bracketDepth === 0 && ch === ',' && chunk[i + 1] === ' ') {
        if (i > segStart) rawSegs.push([segStart, i]);
        i++;
        segStart = i;
        continue;
      }
    }
    i++;
  }
  if (n > segStart) rawSegs.push([segStart, n]);

  function trimEdges(s, e) {
    let strippedLeadingQuote = false;
    while (s < e && /[\s,;:"'“”‘’)\]}/*·×=_^&]/.test(chunk[s])) {
      if (chunk[s] === "'") strippedLeadingQuote = true;
      s++;
    }
    while (e > s) {
      const ch = chunk[e - 1];
      if (/[\s,;:"“”‘’.=<>\/·×([{\\_^&]/.test(ch)) {
        e--;
        continue;
      }
      if (ch === "'") {
        const isMathPrime = !strippedLeadingQuote && e >= s + 2 && /[A-Za-z\u0370-\u03ff)\]}]/.test(chunk[e - 2]);
        if (!isMathPrime) {
          e--;
          continue;
        }
      }
      if (/[+\-−*]/.test(ch) && !(e >= s + 2 && (chunk[e - 2] === '_' || chunk[e - 2] === '^'))) {
        e--;
        continue;
      }
      break;
    }
    return [s, e];
  }

  for (let [s, e] of rawSegs) {
    [s, e] = trimEdges(s, e);
    // Trim unbalanced outer '(' unless half-open "(..., ...]"
    while (s < e && chunk[s] === '(' && !isHalfOpenInterval(chunk.slice(s, e))) {
      if (findBalancedEnd(chunk.slice(s, e), 0, '(', ')') === -1) s++;
      else break;
    }
    while (e > s && chunk[e - 1] === ')' && !isHalfOpenInterval(chunk.slice(s, e))) {
      let d = 0;
      for (let k = s; k < e; k++) {
        if (chunk[k] === '(') d++;
        else if (chunk[k] === ')') d--;
      }
      if (d < 0) e--;
      else break;
    }
    [s, e] = trimEdges(s, e);
    if (e <= s) continue;

    const cand = chunk.slice(s, e);
    const hasStrong = MATH_SIGNAL_RE.test(cand);
    const hasVarEq = !hasStrong && /[A-Za-z\u0370-\u03ff]/.test(cand) && /[=<>]/.test(cand) && !/^[-=<>]+$/.test(cand);
    const hasSimpleBinOp = !hasStrong && !hasVarEq && (
      /(?<![A-Za-z0-9])[A-Za-z\u0370-\u03ff](?:['′])?\s*[+−]\s*(?:[A-Za-z\u0370-\u03ff]|[0-9]+)(?![A-Za-z0-9])/.test(cand)
      || /(?<![A-Za-z0-9])[0-9]+\s*[+−]\s*[A-Za-z\u0370-\u03ff](?![A-Za-z0-9])/.test(cand)
    );
    if (!hasStrong && !hasVarEq && !hasSimpleBinOp) continue;
    if (/^[0-9\s.,+\-−*/÷·()\[\]]+$/.test(cand)) continue;
    if (LEADING_SCRIPT_RE.test(cand)) continue;
    if (/^[∀∃∈∉⊆⊂⊇⊃∪∩⋃⋂∅≤≥≠≈≡≢≍≃∼≪≫∑∏∫∂√∞±×·÷−–∗∘∧∨¬⟹⟺→←↔↦⌊⌋⌈⌉‖∣∤⟨⟩\s]+$/.test(cand)) continue;
    if (/^--?[a-z]/i.test(cand)) continue;
    if (!hasBalancedDelimiters(cand)) continue;

    spans.push({ start: s, end: e, raw: cand, latex: unicodeMathToLatex(cand) });
  }
  return spans.length ? spans : null;
}

function tokenizeBareMath(text) {
  if (typeof text !== 'string' || !text || !BARE_QUICK_RE.test(text)) {
    return text ? [{ type: 'text', value: text }] : [];
  }
  const hits = [];
  let last = 0;
  BARRIER_RE.lastIndex = 0;
  const chunks = [];
  let m;
  while ((m = BARRIER_RE.exec(text)) !== null) {
    const matched = m[0];
    if (matched[0] === '_' || matched[0] === '^') continue;
    if (/^[a-z]{2,}_/.test(matched) && KNOWN_OP_WORDS.has(matched.split('_')[0])) continue;
    if (m.index > last) chunks.push([last, m.index]);
    last = m.index + matched.length;
  }
  if (last < text.length) chunks.push([last, text.length]);

  for (const [cs, ce] of chunks) {
    const spans = extractMathSpansFromChunk(text.slice(cs, ce));
    if (!spans) continue;
    for (const sp of spans) {
      hits.push({ start: cs + sp.start, end: cs + sp.end, raw: sp.raw, latex: sp.latex });
    }
  }
  if (!hits.length) return [{ type: 'text', value: text }];

  const tokens = [];
  let pos = 0;
  for (const hit of hits) {
    if (hit.start > pos) tokens.push({ type: 'text', value: text.slice(pos, hit.start) });
    tokens.push({ type: 'math', value: hit.latex, display: false, raw: hit.raw, bare: true });
    pos = hit.end;
  }
  if (pos < text.length) tokens.push({ type: 'text', value: text.slice(pos) });
  return tokens;
}

function tokenizeTextWithMath(text, { bareMath = true } = {}) {
  if (typeof text !== 'string' || !text) return [];
  const explicit = tokenizeLatex(text);
  if (!bareMath) return explicit;
  const out = [];
  for (const tok of explicit) {
    if (tok.type === 'math') {
      out.push(tok);
      continue;
    }
    for (const sub of tokenizeBareMath(tok.value)) {
      if (sub.type === 'text' && out.length && out[out.length - 1].type === 'text') {
        out[out.length - 1].value += sub.value;
      } else {
        out.push(sub);
      }
    }
  }
  return out;
}

function tokenizeWholeFormula(text) {
  if (typeof text !== 'string' || !text.trim()) return [];
  if (hasLatex(text)) {
    const explicit = tokenizeLatex(text);
    if (explicit.some(t => t.type === 'math')) return explicit;
  }
  const trimmed = text.trim();
  // Require at least one mathematical operator, relation, symbol, or script so plain names like "Erdős" stay untouched.
  if (!MATH_SIGNAL_RE.test(trimmed) && !/[=<>+−×·]/.test(trimmed)) {
    return [{ type: 'text', value: text }];
  }
  // Split multi-formula lists separated by ",  " (e.g. neg-moments, sieve-parity) so cards can wrap across lines.
  const parts = trimmed.split(/(,\s{2,})/);
  const tokens = [];
  for (let idx = 0; idx < parts.length; idx++) {
    const part = parts[idx];
    if (idx % 2 === 1) {
      tokens.push({ type: 'text', value: ', ' });
      continue;
    }
    const piece = part.trim();
    if (!piece) continue;
    const trailingQ = piece.endsWith('?') ? '?' : '';
    const body = trailingQ ? piece.slice(0, -1).trim() : piece;
    if (body) {
      tokens.push({ type: 'math', value: unicodeMathToLatex(body), display: false, raw: body, bare: true });
    }
    if (trailingQ) tokens.push({ type: 'text', value: ' ?' });
  }
  return tokens.length ? tokens : [{ type: 'text', value: text }];
}

function resolveLatexAssetUrls(scriptSrc, siteScript, versions, baseURI = 'https://www.goldbach.tech/') {
  const ver = versions && typeof versions === 'object' ? versions : {};
  const withVersion = (name, key, base, immutable) => {
    const query = !immutable && ver[key] ? `?v=${encodeURIComponent(ver[key])}` : '';
    return new URL(name + query, base).href;
  };
  const primaryBase = scriptSrc ? new URL(scriptSrc, baseURI) : new URL(baseURI);
  const immutable = CDN_BUNDLE_RE.test(primaryBase.pathname);
  const js = withVersion('katex.js', 'js', primaryBase, immutable);
  const css = withVersion('katex.css', 'css', primaryBase, immutable);

  let fallbackJs = null;
  let fallbackCss = null;
  if (siteScript) {
    try {
      const originBase = new URL(siteScript, baseURI);
      const originImmutable = CDN_BUNDLE_RE.test(originBase.pathname);
      const candJs = withVersion('katex.js', 'js', originBase, originImmutable);
      const candCss = withVersion('katex.css', 'css', originBase, originImmutable);
      if (candJs !== js) fallbackJs = candJs;
      if (candCss !== css) fallbackCss = candCss;
    } catch {
      // Ignore invalid fallback hints.
    }
  }
  return { js, css, fallbackJs, fallbackCss };
}

function initLatexAssets() {
  if (typeof document === 'undefined') return assetUrls;
  const script = document.currentScript;
  const embedded = typeof _EMBEDDED_LATEX_VERSIONS !== 'undefined' ? _EMBEDDED_LATEX_VERSIONS : null;
  const baseURI = document.baseURI || (typeof window !== 'undefined' ? window.location?.href : 'https://www.goldbach.tech/');
  assetUrls = resolveLatexAssetUrls(script?.src || '', script?.dataset?.siteScript || '', embedded, baseURI);
  return assetUrls;
}

function loadStylesheet(primary, fallback) {
  return new Promise(resolve => {
    if (!primary) {
      resolve(false);
      return;
    }
    if (document.querySelector('link[data-katex-style="loaded"]')) {
      resolve(true);
      return;
    }
    const existing = document.querySelector('link[data-katex-style]');
    if (existing) {
      existing.addEventListener('load', () => resolve(true), { once: true });
      existing.addEventListener('error', () => resolve(false), { once: true });
      return;
    }
    const attach = (href, retryHref) => {
      const link = document.createElement('link');
      link.rel = 'stylesheet';
      link.href = href;
      link.dataset.katexStyle = 'loading';
      link.addEventListener('load', () => {
        link.dataset.katexStyle = 'loaded';
        resolve(true);
      }, { once: true });
      link.addEventListener('error', () => {
        link.remove();
        if (retryHref) attach(retryHref, null);
        else resolve(false);
      }, { once: true });
      document.head.append(link);
    };
    attach(primary, fallback);
  });
}

function loadScript(primary, fallback) {
  return new Promise(resolve => {
    if (globalThis.katex?.render) {
      resolve(globalThis.katex);
      return;
    }
    if (!primary) {
      resolve(null);
      return;
    }
    const attach = (src, retrySrc) => {
      const script = document.createElement('script');
      script.src = src;
      script.async = true;
      script.dataset.katexScript = 'loading';
      script.addEventListener('load', () => {
        script.dataset.katexScript = 'loaded';
        resolve(globalThis.katex?.render ? globalThis.katex : null);
      }, { once: true });
      script.addEventListener('error', () => {
        script.remove();
        if (retrySrc) attach(retrySrc, null);
        else resolve(null);
      }, { once: true });
      document.head.append(script);
    };
    attach(primary, fallback);
  });
}

function loadKatex() {
  if (katexReady && globalThis.katex?.render) {
    return Promise.resolve(globalThis.katex);
  }
  if (loadPromise) return loadPromise;
  if (!assetUrls.js) initLatexAssets();
  styleFailed = false;
  loadPromise = Promise.all([
    loadStylesheet(assetUrls.css, assetUrls.fallbackCss),
    loadScript(assetUrls.js, assetUrls.fallbackJs),
  ]).then(([cssOk, katex]) => {
    if (!cssOk || !katex?.render) {
      styleFailed = !cssOk;
      loadPromise = null;
      return null;
    }
    katexReady = true;
    return katex;
  });
  return loadPromise;
}

function isExcludedNode(node, root) {
  let el = node.parentElement;
  if (!el) return true;
  if (typeof el.closest === 'function' && el.closest(EXCLUDED_SELECTOR)) return true;
  while (el) {
    if (EXCLUDED_TAGS.has(el.tagName)) return true;
    if (el.classList?.contains('katex') || el.classList?.contains('join-prompt')) return true;
    if (el.hasAttribute?.('data-no-math')) return true;
    if (el === root) break;
    el = el.parentElement;
  }
  return false;
}

function allowsBareMathOnNode(node) {
  const el = node.parentElement;
  if (!el) return false;
  if (INLINE_HTML_MATH_SIBLINGS.has(el.tagName)) return false;
  if (INLINE_HTML_MATH_SIBLINGS.has(node.previousSibling?.tagName) || INLINE_HTML_MATH_SIBLINGS.has(node.nextSibling?.tagName)) {
    return false;
  }
  if (typeof el.closest === 'function' && el.closest(BARE_EXCLUDED_SELECTOR)) return false;
  return true;
}

function isPlainMathSubSup(node) {
  if (!node || (node.tagName !== 'SUB' && node.tagName !== 'SUP')) return false;
  if (node.attributes && node.attributes.length > 0) return false;
  if (!node.childNodes || node.childNodes.length !== 1 || node.firstChild.nodeType !== 3) return false;
  const text = (node.firstChild.nodeValue || '').trim();
  return text.length > 0 && text.length <= 24 && !/[\n\r]/.test(text);
}

function endsWithMathBase(str) {
  if (!str) return false;
  if (/\b(?:19|20)\d{2}$/.test(str)) return false;
  const last = str[str.length - 1];
  if (/[∑∏∫⋃⋂)\]|0-9]/.test(last)) return true;
  const m = str.match(/([A-Za-z\u0370-\u03ff]+)$/);
  if (!m) return false;
  const word = m[1];
  return word.length === 1 || KNOWN_OP_WORDS.has(word);
}

function collectCoalescedSubSupHits(root, hits, consumed) {
  if (typeof root.querySelectorAll !== 'function') return;
  const parents = new Set();
  for (const el of root.querySelectorAll('sub, sup')) {
    if (!isPlainMathSubSup(el)) continue;
    const parent = el.parentElement;
    if (!parent || parents.has(parent)) continue;
    if (EXCLUDED_TAGS.has(parent.tagName)) continue;
    if (typeof parent.closest === 'function' && (parent.closest(EXCLUDED_SELECTOR) || parent.closest(BARE_EXCLUDED_SELECTOR))) {
      continue;
    }
    parents.add(parent);
  }
  for (const parent of parents) {
    const children = [...parent.childNodes];
    let i = 0;
    while (i < children.length) {
      const cur = children[i];
      if (cur.nodeType !== 3) {
        i++;
        continue;
      }
      const run = [cur];
      let combined = cur.nodeValue || '';
      let hasSubSup = false;
      let lastWasSubSup = false;
      let j = i + 1;
      while (j < children.length) {
        const nxt = children[j];
        if (isPlainMathSubSup(nxt) && (lastWasSubSup || endsWithMathBase(combined))) {
          const inner = (nxt.firstChild.nodeValue || '').trim();
          combined += (nxt.tagName === 'SUB' ? `_{${inner}}` : `^{${inner}}`);
          run.push(nxt);
          hasSubSup = true;
          lastWasSubSup = true;
          j++;
          if (j < children.length && children[j].nodeType === 3) {
            combined += children[j].nodeValue || '';
            run.push(children[j]);
            lastWasSubSup = false;
            j++;
          }
          continue;
        }
        break;
      }
      if (hasSubSup) {
        const tokens = tokenizeTextWithMath(combined, { bareMath: true });
        if (tokens.some(t => t.type === 'math')) {
          hits.push([run, tokens]);
          for (const item of run) {
            consumed.add(item);
            if (item.firstChild) consumed.add(item.firstChild);
          }
        }
        i = j;
      } else {
        i++;
      }
    }
  }
}

function collectMathTextNodes(root, { bareMath = true, wholeFormula = false } = {}) {
  const hits = [];
  if (wholeFormula) {
    if (typeof root.querySelector === 'function' && root.querySelector('math, .katex')) return hits;
    const walker = document.createTreeWalker(root, 4);
    const nodes = [];
    let node;
    while ((node = walker.nextNode())) {
      if (node.nodeValue && node.nodeValue.trim() && !isExcludedNode(node, root)) nodes.push(node);
    }
    if (nodes.length === 1) {
      const tokens = tokenizeWholeFormula(nodes[0].nodeValue);
      if (tokens.some(t => t.type === 'math')) hits.push([nodes[0], tokens]);
      return hits;
    }
  }
  const consumed = new Set();
  if (bareMath) collectCoalescedSubSupHits(root, hits, consumed);
  const walker = document.createTreeWalker(root, 4);
  let node;
  while ((node = walker.nextNode())) {
    if (consumed.has(node)) continue;
    const value = node.nodeValue;
    if (!value || isExcludedNode(node, root)) continue;
    const useBare = bareMath && allowsBareMathOnNode(node);
    if (!hasLatex(value) && !(useBare && BARE_QUICK_RE.test(value))) continue;
    const tokens = tokenizeTextWithMath(value, { bareMath: useBare });
    if (tokens.some(t => t.type === 'math')) hits.push([node, tokens]);
  }
  return hits;
}

function plainTextOf(el) {
  if (!el) return '';
  return el.dataset?.mathSource ?? el.textContent ?? '';
}

function applyKatexTokens(katex, hits, inlineOnly, wholeFormula) {
  const markedParents = new Set();
  for (const [target] of hits) {
    const first = Array.isArray(target) ? target[0] : target;
    const parent = first?.parentElement;
    if (parent && !markedParents.has(parent)) {
      markedParents.add(parent);
      if (parent.dataset && parent.dataset.mathSource === undefined) {
        parent.dataset.mathSource = parent.textContent;
      }
    }
  }
  for (const [target, tokens] of hits) {
    const nodeList = Array.isArray(target) ? target : [target];
    const anchor = nodeList[0];
    const parent = anchor?.parentNode;
    if (!parent) continue;
    const frag = document.createDocumentFragment();
    const container = wholeFormula ? document.createElement('span') : frag;
    if (wholeFormula) {
      const mathCount = tokens.filter(t => t.type === 'math').length;
      container.className = mathCount > 1 ? 'math-formula-wrap math-formula-multi' : 'math-formula-wrap';
    }
    for (const token of tokens) {
      if (token.type === 'text') {
        container.append(document.createTextNode(token.value));
        continue;
      }
      const host = document.createElement('span');
      const displayMode = !inlineOnly && token.display;
      try {
        katex.render(token.value, host, { ...KATEX_RENDER_OPTIONS, displayMode });
        container.append(...host.childNodes);
      } catch {
        container.append(document.createTextNode(token.raw));
      }
    }
    if (wholeFormula) frag.append(container);
    parent.insertBefore(frag, anchor);
    for (const oldNode of nodeList) {
      if (oldNode.parentNode === parent) parent.removeChild(oldNode);
    }
  }
}

function flushPending() {
  const entries = [...pendingTargets.entries()];
  pendingTargets.clear();
  for (const [target, opts] of entries) {
    if (target.isConnected) renderMathIn(target, opts);
  }
}

function renderMathIn(root, options = {}) {
  if (!root || typeof document === 'undefined' || typeof document.createTreeWalker !== 'function') return false;
  if (EXCLUDED_TAGS.has(root.tagName) || root.classList?.contains('katex') || root.classList?.contains('join-prompt')) {
    return false;
  }
  const bareMath = options.bareMath !== false;
  const wholeFormula = Boolean(options.wholeFormula);
  const hits = collectMathTextNodes(root, { bareMath, wholeFormula });
  if (!hits.length) return false;

  const inlineOnly = Boolean(options.inlineOnly);
  const katex = globalThis.katex;
  if (katex?.render && (katexReady || (!loadPromise && !styleFailed))) {
    applyKatexTokens(katex, hits, inlineOnly, wholeFormula);
    return true;
  }

  pendingTargets.set(root, { inlineOnly, bareMath, wholeFormula });
  loadKatex().then(loaded => {
    if (loaded) flushPending();
  });
  return true;
}

// --- deploy/src/js/api.mjs ---
/*
 * 【模块职责】公共只读 API 请求层与任务详情 LRU 缓存（api.mjs）
 * 【设计意图】统一管理带 15 秒超时控制的公共 JSON 拉取、折叠面板加载/重试态与单题详情缓存，
 *            防止用户反复点击同一引理产生冗余请求。
 * 【核心实现】导出 `fetchPublicJson`、`loadDisclosure`（统一 loading/retry 渲染）、
 *            `loadTaskDetail`（30 秒 TTL + 最多 48 条 LRU 缓存）与 `loadTaskPage`。
 */


async function fetchPublicJson(url) {
  const response = await fetch(url, { signal: AbortSignal.timeout(15000) });
  if (!response.ok) throw new Error("Public data unavailable");
  return response.json();
}

function loadDisclosure(target, request, render) {
  target.setAttribute('aria-busy', 'true');
  const loadingLabel = lang === 'zh' ? '正在加载详情…' : 'Loading details…';
  target.replaceChildren(element('p', loadingLabel, 'detail-context'));
  request().then(data => {
    if (!target.isConnected) return;
    target.removeAttribute('aria-busy');
    render(data);
  }).catch(() => {
    if (!target.isConnected) return;
    target.removeAttribute('aria-busy');
    const retry = element('button', lang === 'zh' ? '重试' : 'Retry', 'button');
    retry.type = 'button';
    retry.addEventListener('click', () => loadDisclosure(target, request, render));
    target.replaceChildren(element('p', strings.failure, 'detail-context'), retry);
  });
}

function loadTaskDetail(id) {
  const now = Date.now();
  const cached = appState.taskDetails.get(id);
  if (cached && cached.until > now) return cached.request;
  const entry = { until: now + 30000 };
  entry.request = fetchPublicJson('api/task?lemma=' + encodeURIComponent(id)).catch(error => {
    if (appState.taskDetails.get(id) === entry) appState.taskDetails.delete(id);
    throw error;
  });
  appState.taskDetails.delete(id);
  appState.taskDetails.set(id, entry);
  if (appState.taskDetails.size > 48) appState.taskDetails.delete(appState.taskDetails.keys().next().value);
  return entry.request;
}

function invalidateTaskDetail(id) {
  if (id) appState.taskDetails.delete(id);
}

function loadTaskPage(params) {
  return fetchPublicJson('api/task-page?' + new URLSearchParams({ lang, ...params }));
}

function controlPlaneUrl(path) {
  const base = typeof window !== 'undefined' && window.location?.origin
    ? window.location.origin
    : (typeof document !== 'undefined' && document.baseURI ? new URL(document.baseURI).origin : 'https://www.goldbach.tech');
  return new URL(path, base).href;
}

async function fetchHardFlagPermission() {
  const response = await fetch(controlPlaneUrl('/api/v1/hard-flags/my-permission?optional=1'), {
    credentials: 'same-origin',
    cache: 'no-store',
    signal: AbortSignal.timeout(10000),
  });
  if (!response.ok) throw new Error('Permission check unavailable');
  return response.json();
}

async function submitHardFlag(taskId, payload) {
  const response = await fetch(controlPlaneUrl('/api/v1/tasks/' + encodeURIComponent(taskId) + '/hard-flag'), {
    method: 'POST',
    credentials: 'same-origin',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...payload, source_channel: 'web' }),
    signal: AbortSignal.timeout(15000),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const err = new Error(data.message || data.error || 'Hard-flag submission failed');
    err.status = response.status;
    err.code = data.error || 'http_error';
    err.details = data.details;
    throw err;
  }
  return data;
}

// --- deploy/src/js/evidence.mjs ---
/*
 * 【模块职责】单题拆题树证据、额外证明与认领统计面板（evidence.mjs）
 * 【设计意图】把结构最复杂的单题详情证据渲染块（拆题树、经复核补充解答、积分与历史认领指标卡）
 *            拆成独立模块，同时严格保持 `taskClaimMetrics(gap)` 签名兼容既有 `task-detail.test.cjs` 单测。
 * 【核心实现】导出 `cutEvidence`（拆题状态/前提进度/反证/组合证明）、`additionalProofEvidence`（复核补充解答）
 *            与 `taskClaimMetrics`（共享奖池截止与平分状态、近 3 分钟心跳报备人数、历史认领状态 chips）。
 */


function cutEvidence(gap) {
  const zh = lang === 'zh';
  const block = element('div', undefined, 'detail-context');
  const reasons = {
    cuts_closed: zh ? '已暂停新的拆题' : 'New cuts are paused',
    cut_depth_limit: zh ? '已到拆题深度上限' : 'Cut depth limit reached',
    cut_limit: zh ? '有效拆法数已达上限' : 'Live cut limit reached',
    cut_inactive: zh ? '所属拆法已停用' : 'Cut branch is inactive',
    superseded_by_parent: zh ? '下游目标已由其他路径解决' : 'Downstream target already settled',
    parent_removed: zh ? '父题已移除' : 'Parent task removed',
    claims_closed: closedClaimLabel(gap),
    settled: zh ? '此题已结案' : 'This task is settled'
  };
  const states = {
    live: zh ? '可继续' : 'Live', refuted: zh ? '前提已证伪' : 'Premise refuted',
    completed: zh ? '已组合证明' : 'Completed', superseded: zh ? '父题已结案' : 'Parent settled',
    surplus: zh ? '未采用' : 'Unused'
  };
  block.append(element('p', [
    gap.takes_cuts ? (zh ? '可提交拆题' : 'Open for cuts') : reasons[gap.cut_reason],
    (zh ? '深度 ' : 'Depth ') + (gap.depth || 0),
    (zh ? '有效拆法 ' : 'Live cuts ') + (gap.reductions_live || 0)
  ].filter(Boolean).join(' · ')));
  const credit = (row, item) => {
    if (item.handle) row.append(' · @' + item.handle);
    if (item.pr) row.append(' · ', anchor('PR #' + item.pr, repository + '/pull/' + item.pr));
    if (item.head) row.append(' · ', runLink({run_id: item.run_id || item.run, head_sha: item.head}, item.head.slice(0, 8)));
  };
  const cuts = gap.cuts || [];
  if (gap.cut_inputs && cuts.filter(cut => cut.status === 'live').length > 1) {
    block.append(element('p', zh
      ? '每套拆法都需要其全部前提。任一套齐备即可进入组合核验。'
      : 'Each live cut needs all its premises. Any complete set can go to assembly.'));
  }
  for (const cut of cuts) {
    const row = element('p', (zh ? '拆法' : 'Cut') + ' · ' + states[cut.status]);
    if (cut.reason) row.append(' · ' + (reasons[cut.reason] || cut.reason));
    if (cut.points) row.append(' · +' + cut.points.toLocaleString(locale) + ' ' + strings.pointsUnit);
    credit(row, cut);

    const children = cut.children;
    const inputs = gap.cut_inputs;
    if (cut.status === 'live' && children.length && children.every(id => typeof inputs?.[id]?.proved === 'boolean')) {
      const proved = children.filter(id => inputs[id].proved).length;
      row.append(` · ${zh ? '已证前提' : 'Proved premises'} ${proved}/${children.length}`);
      const list = element('ul');
      for (const id of children) {
        const input = inputs[id];
        const label = input.proved ? (zh ? '已证' : 'Proved') : (zh ? '待证' : 'Unproved');
        const item = element('li', label + ' · ');
        const link = taskLink(id, input.plain_statement?.[lang] || id);
        link.title = id;
        item.append(link);
        list.append(item);
      }
      block.append(row, list);
    } else {
      for (const id of children) row.append(' · ', taskLink(id));
      block.append(row);
    }
  }
  if (gap.cut_origin?.contributor_wording) {
    const cutPr = Number(gap.cut_origin.pr);
    const cutHref = cutPr > 0 ? repository + '/pull/' + cutPr
      : (typeof gap.cut_origin.head === 'string' && /^[a-f0-9]{40}$/.test(gap.cut_origin.head)
          ? repository + '/commit/' + gap.cut_origin.head : '');
    if (cutHref) {
      block.append(anchor(zh ? '查看拆题作者的双语说明' : 'Bilingual wording from the cut author', cutHref));
    }
  }
  if (gap.refutation?.handle) {
    const row = element('p', zh ? '已核验反证' : 'Verified refutation');
    credit(row, gap.refutation);
    if (gap.refutation.module) {
      row.append(' · ', anchor(zh ? '反证源码' : 'Refutation source', repository + '/blob/' +
        gap.refutation.head + '/lean/' + gap.refutation.module.replaceAll('.', '/') + '.lean'));
    }
    block.append(row);
  }
  const staticReds = Array.isArray(gap.static_reductions) ? gap.static_reductions : [];
  for (const red of staticReds) {
    const inputs = Array.isArray(red.inputs) ? red.inputs : [];
    const bridgeId = red.bridge;
    const bridgeVerified = Boolean(red.bridge_verified);
    const countedPremises = [...new Set(bridgeId && !bridgeVerified ? [...inputs, bridgeId] : inputs)];
    const nodes = gap.dependency_nodes || {};
    const provedCount = countedPremises.filter(id => !nodes[id]?.refuted && (nodes[id]?.proved || nodes[id]?.resolved)).length;
    const row = element('p', (zh ? '静态归约' : 'Static reduction') +
      (countedPremises.length ? ` · ${zh ? '已证条件' : 'Proved conditions'} ${provedCount}/${countedPremises.length}` : ''));
    const list = element('ul');
    for (const id of countedPremises) {
      const node = nodes[id];
      const isBridge = id === bridgeId;
      const refuted = Boolean(node?.refuted);
      const done = !refuted && Boolean(node?.proved || node?.resolved);
      const stateLabel = refuted ? (zh ? '已证伪' : 'Refuted') : done ? (zh ? '已证' : 'Proved') : (zh ? '待证' : 'Unproved');
      const roleLabel = isBridge ? (zh ? '桥接蕴涵' : 'Bridge') : (zh ? '输入前提' : 'Premise');
      const item = element('li', `${stateLabel} · ${roleLabel} · `);
      const link = taskLink(id, node?.plain_statement?.[lang] || id, node?.problem);
      link.title = id;
      item.append(link);
      if (node?.problem && node.problem !== (topic || 'goldbach')) {
        item.append(' [' + node.problem + ']');
      }
      list.append(item);
    }
    if (bridgeId && bridgeVerified) {
      const bridgeLabel = red.bridge_plain_statement?.[lang] || bridgeId;
      const item = element('li', `${zh ? '已核验' : 'Verified'} · ${zh ? '桥接蕴涵' : 'Bridge'} · `);
      const code = element('span', bridgeLabel);
      code.title = bridgeId;
      item.append(code);
      list.append(item);
    }
    block.append(row, list);
  }
  if (gap.assembly) {
    const details = element('details');
    details.append(element('summary', zh ? '父题组合证明与贡献者' : 'Composed proof and contributors'));
    const add = (node) => {
      const row = element('p', node.gap);
      credit(row, node);
      details.append(row);
      for (const premise of node.premises || []) add(premise);
    };
    add(gap.assembly.proof);
    details.append(element('pre', gap.assembly.source));
    block.append(details);
  }
  return block;
}

function dependencyEvidence(gap) {
  const deps = Array.isArray(gap.depends_on) ? gap.depends_on : [];
  const dependents = Array.isArray(gap.dependents) ? gap.dependents : [];
  if (!deps.length && !dependents.length) return '';
  const zh = lang === 'zh';
  const currentProblem = topic || 'goldbach';
  const nodes = gap.dependency_nodes || {};
  const block = element('div', undefined, 'detail-context detail-dependencies');
  const renderGroup = (title, ids) => {
    if (!ids.length) return;
    block.append(element('p', title));
    const list = element('ul');
    for (const id of ids) {
      const node = nodes[id];
      const refuted = Boolean(node?.refuted);
      const done = !refuted && Boolean(node?.proved || node?.resolved);
      const stateLabel = refuted ? (zh ? '已证伪' : 'Refuted') : done ? (zh ? '已证' : 'Proved') : (zh ? '待证' : 'Open');
      const item = element('li', stateLabel + ' · ');
      const link = taskLink(id, node?.plain_statement?.[lang] || id, node?.problem);
      link.title = id;
      item.append(link);
      if (node?.problem && node.problem !== currentProblem) {
        item.append(' [' + node.problem + ']');
      }
      list.append(item);
    }
    block.append(list);
  };
  renderGroup(zh ? `上游依赖（${deps.length}）` : `Prerequisites (${deps.length})`, deps);
  renderGroup(zh ? `下游影响（${dependents.length}）` : `Supports (${dependents.length})`, dependents);
  return block;
}

function additionalProofEvidence(gap) {
  const entries = Array.isArray(gap.additional_proofs) ? gap.additional_proofs : [];
  if (!entries.length) return '';
  const zh = lang === 'zh';
  const block = element('section', undefined, 'detail-additional-proofs');
  block.append(element('h4', zh ? '经复核的补充解答' : 'Re-verified additional proofs'));
  const list = element('ul');
  const reasonLabels = {
    kproof_redeclares_false_positive: zh ? '平台误判复核通过' : 'Re-verified after checker false positive',
    platform_false_positive: zh ? '平台误判复核通过' : 'Re-verified after platform false positive',
    independent_proof: zh ? '独立备选证明' : 'Independent alternative proof',
  };
  for (const entry of entries) {
    const item = element('li');
    const head = element('p', undefined, 'detail-additional-head');
    if (entry.handle) head.append(element('strong', '@' + entry.handle));
    const label = reasonLabels[entry.reason] || entry.reason;
    if (label) head.append(head.childNodes.length ? ' · ' : '', label);
    if (Number.isSafeInteger(entry.original_run_id) && entry.original_run_id > 0) {
      head.append(' · #' + entry.original_run_id);
    }
    item.append(head);

    const times = [];
    if (Number.isSafeInteger(entry.original_submitted_at) && entry.original_submitted_at > 0) {
      times.push((zh ? '原始提交：' : 'Original submission: ') + eventTime.format(new Date(entry.original_submitted_at * 1000)));
    }
    if (Number.isSafeInteger(entry.reverified_at) && entry.reverified_at > 0) {
      times.push((zh ? '复核通过：' : 'Re-verified: ') + eventTime.format(new Date(entry.reverified_at * 1000)));
    }
    if (times.length) item.append(element('p', times.join(' · '), 'detail-additional-meta'));

    const links = element('p', undefined, 'detail-additional-links');
    const sha = typeof entry.commit_sha === 'string' && /^[a-f0-9]{40}$/.test(entry.commit_sha) ? entry.commit_sha : '';
    const filePath = typeof entry.file_path === 'string'
      && /^lean\/[A-Za-z0-9_./-]+\.lean$/.test(entry.file_path)
      && !entry.file_path.includes('..')
      ? entry.file_path : '';
    if (sha) {
      links.append(anchor((zh ? 'Git 提交 ' : 'Commit ') + sha.slice(0, 8), repository + '/commit/' + sha, 'evidence-link'));
    }
    if (sha && filePath) {
      links.append(' · ', anchor(zh ? '查看归档源码' : 'View archived proof', repository + '/blob/' + sha + '/' + filePath, 'evidence-link'));
    }
    if (links.childNodes.length) item.append(links);
    list.append(item);
  }
  block.append(list);
  return block;
}

function taskClaimMetrics(gap) {
  const zh = lang === 'zh';
  const fmt = n => n.toLocaleString(locale);
  const isSettled = Boolean(gap.proved || gap.resolved || gap.refutation?.status === 'verified');
  const working = Number.isInteger(gap.active_claims) ? gap.active_claims : 0;
  const pending = Number.isInteger(gap.pending_verifications) ? gap.pending_verifications : 0;
  const activeTotal = working + pending;
  const activeClaimers = Number.isInteger(gap.active_claimers) ? gap.active_claimers : activeTotal;
  const hist = gap.claim_history || {};
  const totalClaims = Number.isInteger(hist.total_claims) ? hist.total_claims : 0;
  const uniqueClaimers = Number.isInteger(hist.unique_claimers) ? hist.unique_claimers : 0;
  const released = Number.isInteger(hist.released) ? hist.released : 0;
  const expired = Number.isInteger(hist.expired) ? hist.expired : 0;
  const rejected = Number.isInteger(hist.rejected) ? hist.rejected : 0;
  const accepted = Number.isInteger(hist.accepted) ? hist.accepted : 0;
  const interrupted = Number.isInteger(hist.interrupted) ? hist.interrupted : 0;

  const grid = element('dl', undefined, 'detail-metrics');
  const addMetric = (title, primary, secondaryNode, wide = false) => {
    const item = element('div', undefined, wide ? 'detail-metric detail-metric-wide' : 'detail-metric');
    item.append(element('dt', title), element('dd', primary, 'detail-metric-value'));
    if (secondaryNode) {
      item.append(typeof secondaryNode === 'string'
        ? element('dd', secondaryNode, 'detail-metric-sub')
        : secondaryNode);
    }
    grid.append(item);
  };

  let scoreValue = '—';
  let scoreSub = '';
  const pool = gap.reward_pool;
  if (pool?.opened_at) {
    scoreValue = zh ? `共享奖池 ${fmt(pool.points)} 分` : `Pool · ${fmt(pool.points)} pts`;
    const cutoff = new Date(pool.closes_at * 1000).toLocaleString(locale);
    scoreSub = pool.finalized_at ? (zh ? '已平分' : 'Shares posted')
      : gap.claims_closed ? closedClaimLabel(gap)
      : Date.now() >= pool.closes_at * 1000 ? (zh ? '已截止，等待结算' : 'Closed · awaiting settlement')
      : (zh ? '交卷截止 ' : 'Submit before ') + cutoff;
    if (pool.opener_handle) scoreSub += (zh ? ' · 首解 @' : ' · First accepted @') + pool.opener_handle;
  } else if (isSettled) {
    if (Number.isSafeInteger(gap.settled_points)) {
      scoreValue = zh ? `结算 ${fmt(gap.settled_points)} 分` : `Settled · ${fmt(gap.settled_points)} pts`;
      scoreSub = zh ? '首解权威核验积分' : 'First-resolution award';
    } else {
      scoreValue = zh ? '已结案' : 'Settled';
      scoreSub = gap.assembly
        ? (zh ? '由子题组合证明结案' : 'Settled via premise assembly')
        : (zh ? '无单独结算积分记录' : 'No standalone lease award');
    }
  } else if (gap.claims_closed) {
    scoreValue = zh ? '已停止认领' : 'Claims closed';
    scoreSub = Number.isSafeInteger(gap.points)
      ? (zh ? `冻结前 ${fmt(gap.points)} 分` : `${fmt(gap.points)} pts before close`)
      : closedClaimLabel(gap);
  } else if (Number.isSafeInteger(gap.points)) {
    scoreValue = zh ? `当前 ${fmt(gap.points)} 分` : `Current ${fmt(gap.points)} pts`;
    scoreSub = zh ? '每满 3 分钟未解决 +1 分' : '+1 pt per 3 min unsolved';
  }
  addMetric(zh ? '题目分数' : 'Task score', scoreValue, scoreSub);

  const currentPrimary = activeClaimers > 0
    ? (zh ? `当前 ${fmt(activeClaimers)} 人认领` : `${fmt(activeClaimers)} ${activeClaimers === 1 ? 'person' : 'people'} claiming`)
    : (zh ? '当前 0 人认领' : '0 people claiming');
  let currentSub;
  if (activeTotal > 0) {
    currentSub = zh
      ? `${fmt(working)} 份认领中 · ${fmt(pending)} 份待核验`
      : `${fmt(working)} working · ${fmt(pending)} awaiting verification`;
  } else if (isSettled) {
    currentSub = zh ? '此题已结案，无进行中认领' : 'Settled · no active claims';
  } else if (gap.claims_closed) {
    currentSub = closedClaimLabel(gap);
  } else {
    currentSub = zh ? '当前无人占用' : 'Currently unclaimed';
  }
  if (Number.isInteger(gap.reported_users)) {
    addMetric(zh ? '正在做题（近 3 分钟报备）' : 'Working on this task (last 3 minutes)', zh ? `${fmt(gap.reported_users)} 人` : fmt(gap.reported_users),
      zh ? `${fmt(pending)} 份待核验 · 连续心跳每满 1 小时保底 +1 分`
        : `${fmt(pending)} awaiting verification · +1 guaranteed pt per continuous heartbeat hour`);
  } else {
    addMetric(zh ? '目前认领情况' : 'Current claims', currentPrimary, currentSub);
  }

  if (totalClaims === 0) {
    addMetric(
      zh ? '历史认领情况' : 'Claim history',
      zh ? '暂无认领记录' : 'No claims recorded yet',
      zh ? '尚无历史认领与释放记录' : 'No historical claim activity',
      true
    );
  } else {
    const historyPrimary = zh
      ? `历史累计 ${fmt(totalClaims)} 人次认领 · ${fmt(uniqueClaimers)} 人参与`
      : `${fmt(totalClaims)} total ${totalClaims === 1 ? 'claim' : 'claims'} · ${fmt(uniqueClaimers)} ${uniqueClaimers === 1 ? 'person' : 'people'}`;
    const breakdown = element('dd', undefined, 'detail-metric-sub detail-history-breakdown');
    const chips = [];
    if (activeTotal > 0) {
      chips.push([zh ? `进行中 ${fmt(activeTotal)}` : `Active ${fmt(activeTotal)}`, 'is-active']);
    }
    chips.push(
      [zh ? `已释放 ${fmt(released)}` : `Released ${fmt(released)}`, ''],
      [zh ? `超时 ${fmt(expired)}` : `Expired ${fmt(expired)}`, ''],
      [zh ? `未通过 ${fmt(rejected)}` : `Rejected ${fmt(rejected)}`, ''],
      [zh ? `已通过 ${fmt(accepted)}` : `Accepted ${fmt(accepted)}`, accepted > 0 ? 'is-accepted' : '']
    );
    if (interrupted > 0) {
      chips.push([zh ? `核验中断 ${fmt(interrupted)}` : `Interrupted ${fmt(interrupted)}`, '']);
    }
    for (const [label, modifier] of chips) {
      breakdown.append(element('span', label, modifier ? 'history-chip ' + modifier : 'history-chip'));
    }
    addMetric(zh ? '历史认领情况' : 'Claim history', historyPrimary, breakdown, true);
  }
  return grid;
}

// --- deploy/src/js/tasks.mjs ---
/*
 * 【模块职责】路线筛选、引理状态机、任务表分页与详情弹窗（tasks.mjs）
 * 【设计意图】将任务浏览与详情交互内聚为单一业务模块，显式读写 `appState`；
 *            把核心状态判断（`gapStatus` / `canClaim` / `assigned`）纯化，支持原生 Node ESM 单元测试。
 * 【核心实现】导出 `programOf`、`programName`、`assigned`、`gapStatus`、`canClaim`、`rememberTasks`、
 *            `renderProgramCounts`、`chooseProgram`、`updateRouteActivity`、`openGap`、`drawGapDetail`、
 *            `lemmaRow`、`renderLemmas`、`setPage` 与事件总绑定 `initTasks()`。
 */


function programOf(gap) {
  if (dom.programs.has(gap.route_id)) return gap.route_id;
  if (dom.programs.has(gap.track)) return gap.track;
  if (dom.programs.has(gap.program)) return gap.program;
  return gap.route_id || gap.track || 'unclassified';
}

function programName(key) {
  return plainTextOf(dom.programs.get(key)?.querySelector('.program-name'));
}

function assigned(gap) {
  return !gap.proved && Object.hasOwn(strings.assignments, appState.assignments[gap.id]);
}

function gapStatus(gap) {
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

function canClaim(gap) {
  if (gap.claims_closed) return false;
  if (gap.reward_pool?.closes_at) return Date.now() < gap.reward_pool.closes_at * 1000;
  return !gap.refutation && !gap.proved && !gap.resolved && (!assigned(gap) || gap.parallel === true);
}

function challengeOnlySummary(gap) {
  if (!gap?.challenge_only || gap.claims_closed) return null;
  return {
    badge: lang === 'zh' ? '核心挑战' : 'Challenge',
    title: lang === 'zh' ? '核心开放难题 · 仅按 ID 主动挑战' : 'Open research challenge · claim explicitly by ID',
  };
}

function hardFlagSummary(gap) {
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

function canHardFlag(gap) {
  return Boolean(
    gap
    && !gap.hard_flag
    && !gap.proved
    && !gap.resolved
    && !gap.refutation
    && !gap.claims_closed
  );
}

function rememberTasks(rows) {
  for (const gap of rows) {
    appState.gapRoutes.set(gap.id, programOf(gap));
    if (gap.assignment) appState.assignments[gap.id] = gap.assignment;
    else delete appState.assignments[gap.id];
  }
}

function renderProgramCounts(programCounts) {
  for (const [key, button] of dom.programs) {
    const { total = 0, verified = 0, active = 0 } = programCounts[key] || {};
    button.classList.toggle('route-active', active > 0);
    button.querySelector('.program-count').textContent = strings.programCount(verified, total)
      + ' · ' + active + (lang === 'zh' ? ' 进行中' : ' in progress');
  }
}

function chooseProgram(program) {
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

function updateRouteActivity(panels) {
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

function openGap(id) {
  appState.selectedGap = id;
  renderGapDetail();
  if (!dom.lemmaDialog.open) dom.lemmaDialog.showModal();
  dom.detailContent.scrollTop = 0;
}

function renderGapDetail() {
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

function drawGapDetail(gap) {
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

function lemmaRow(gap) {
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

async function renderLemmas() {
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

function setPage(page) {
  appState.lemmaPage = page;
  renderLemmas();
}

function appendRouteLink(parent, id) {
  const route = appState.gapRoutes.get(id);
  if (route && dom.programs.has(route)) parent.append(anchor(programName(route), '#track-' + route, 'log-note'));
}

function initTasks() {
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

// --- deploy/src/js/rankings.mjs ---
/*
 * 【模块职责】贡献者排行榜、AI 归因榜与渐进无限滚动（rankings.mjs）
 * 【设计意图】隔离全站最复杂的排行榜视图（小时榜/总榜/模型厂商/具体模型/Harness 五路数据源 +
 *            SVG 品牌图标懒加载 + IntersectionObserver 分页），不与其他页面状态耦合。
 * 【核心实现】导出 `ensureBrandSprite`、`agentBrandIcon`、`renderRankingRow`、`renderAgentRankingRow`、
 *            `seedRankingFeeds`、`mountProgressiveRankings`、`renderAgentColumns`、`selectRankingMode`、
 *            `renderRankings` 与事件绑定 `initRankings()`。
 */


const SVG_NS = 'http://www.w3.org/2000/svg';
const XLINK_NS = 'http://www.w3.org/1999/xlink';
const BRAND_ICON_KEY = /^[a-z0-9][a-z0-9-]{0,31}$/;

function ensureBrandSprite() {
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

function agentBrandIcon(entry, kind = 'models') {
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

function renderRankingResult(entry, period) {
  const result = element('div', undefined, 'ranking-result');
  const hasPoints = Number.isFinite(entry.points);
  const score = element('span', '+' + (hasPoints ? entry.points : entry.accepted).toLocaleString(locale, {maximumFractionDigits: 2}), 'ranking-score');
  if (hasPoints) score.append(element('span', strings.pointsUnit, 'ranking-unit'));
  const detail = [];
  if (hasPoints && Number.isSafeInteger(entry.accepted)) detail.push(strings.verifiedCount(entry.accepted));
  if (entry.cuts) detail.push(entry.cuts.toLocaleString(locale) + (lang === 'zh' ? ' 套拆题' : entry.cuts === 1 ? ' cut' : ' cuts'));
  if (entry.heartbeat_points) {
    detail.push(lang === 'zh'
      ? `含心跳保底 +${entry.heartbeat_points.toLocaleString(locale)} 分`
      : `incl. +${entry.heartbeat_points.toLocaleString(locale)} heartbeat bonus`);
  }
  detail.push(period);
  result.append(score, element('span', detail.join(' · '), 'ranking-period'));
  return result;
}

function isProofMeshContributor(contributor) {
  if (contributor.handle.toLowerCase() === 'zhu-chen') return true;
  const profile = zhihuUrl(contributor.zhihu?.profile_url, 'profile');
  return profile !== null && /^\/people\/littlejuruo\/?$/.test(new URL(profile).pathname);
}

function renderRankingRow(contributor, index, mode) {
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

function updateRankingTimes() {
  for (const date of document.querySelectorAll('[data-rank-time]')) {
    date.textContent = rankingTimeText(Number(date.dataset.rankTime));
  }
}

function renderAgentRankingRow(entry, index, kind = 'models') {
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

function seedRankingFeeds(rankings, agentRankings) {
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

function updateRankingFade(scrollEl, hasMoreRemote = false) {
  const canScrollDown = scrollEl.scrollHeight - scrollEl.clientHeight - scrollEl.scrollTop > 6;
  scrollEl.classList.toggle('has-more-below', canScrollDown || hasMoreRemote);
}

function mountProgressiveRankings(scrollEl, key, renderRow, emptyText) {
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

function renderAgentColumns(container) {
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

function renderRankingMode() {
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

function selectRankingMode(mode) {
  appState.rankingMode = mode;
  for (const button of dom.rankingsModes) button.setAttribute('aria-pressed', String(button.dataset.rankingMode === mode));
  renderRankingMode();
  placePill(dom.rankingsModes[0]?.parentElement);
}

function renderRankings(rankings, agentRankings) {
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

function initRankings() {
  for (const button of dom.rankingsModes) {
    button.addEventListener('click', () => {
      selectRankingMode(button.dataset.rankingMode);
      staggerIn(appState.rankingMode === 'agents' ? document.querySelector('#agent-ranking-columns .ranking-scroll') : dom.rankingsList);
    });
  }
}

// --- deploy/src/js/records.mjs ---
/*
 * 【模块职责】研究台实时动态、权威核验记录分页与 LPF 指数面板（records.mjs）
 * 【设计意图】把研究台动态流、权威核验日志（含按需懒加载 Evidence Manifest）和二次素数 LPF 纪录卡片
 *            整合为独立记录视图模块，统一管理分页控件状态同步。
 * 【核心实现】导出 `renderLogEntry`、`renderActivity`、`renderDesk`、`activityTotalPages`、`renderActivityPage`、
 *            `goActivityPage`、`renderResults`、`syncRecordControls`、`loadRecordPage`、`renderExponent` 与 `initRecords()`。
 */


function proofCertificateHref(run) {
  if (run.certificate !== true) return null;
  return 'certificate?' + new URLSearchParams({run: run.run_id, attempt: run.run_attempt, lang});
}

function renderLogEntry(run) {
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

function renderActivity(event) {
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

function showDeskNotice(message) {
  if (dom.deskNotice.textContent !== message) dom.deskNotice.textContent = message;
  dom.deskNotice.hidden = !message;
}

function renderDesk(desk) {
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

function activityTotalPages() {
  return Math.max(1, Math.ceil(appState.activityItems.length / ACTIVITY_PAGE_SIZE));
}

function renderActivityPage() {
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

function goActivityPage(targetPage) {
  const totalPages = activityTotalPages();
  const clamped = Math.max(1, Math.min(totalPages, targetPage));
  appState.activityPage = clamped - 1;
  renderActivityPage();
}

function renderResults(results) {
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

function syncRecordControls() {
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

async function loadRecordPage(targetPage) {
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

function renderExponent(record) {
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

function initRecords() {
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

// --- deploy/src/js/research-map.mjs ---
/*
 * 【模块职责】交互式黑板研究地图组件（research-map.mjs）
 * 【设计意图】把原内联自执行 IIFE 改造为标准 ES Module 工厂函数 `createResearchMap()`，显式声明全部外部依赖
 *            （`api` / `config` / `dom` / `evidence` / `motion` / `state` / `tasks`），消除所有旧闭包隐式全局引用，
 *            既支持浏览器单包执行也支持原生 Node ESM 单元测试。
 * 【核心实现】导出 `createResearchMap()`，负责路线层级 DAG 渲染、横竖排切换、依赖链高亮、路线子视图搜索与 SVG 连线绘制。
 */


function createResearchMap() {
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

// --- deploy/src/js/marquee.mjs ---
/*
 * 【模块职责】赞助墙无限跑马灯与交互滚动物理引擎（marquee.mjs）
 * 【设计意图】赞助墙滚动逻辑与核心研究台数据零耦合，单独拆为纯 UI 独立组件，方便后续更换赞助商展示形式。
 * 【核心实现】导出 `initSponsorMarquee()`（无缝克隆循环、指针拖拽/悬停暂停、减动效降级）与
 *            `scheduleSponsorMarquee()`（视口接近 350px 时按需懒启动）。
 */


function initSponsorMarquee(grid) {
  if (!grid) return;
  const originals = Array.from(grid.children).filter(node => node.tagName === 'FIGURE');
  if (originals.length < 4) return;

  const prepCard = card => {
    for (const el of card.querySelectorAll('a, img')) {
      el.draggable = false;
      if (el.tagName === 'IMG') el.loading = 'eager';
    }
    return card;
  };
  originals.forEach(prepCard);

  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  const BASE_SPEED = 200; // px/s drift
  let rafId = 0;
  let lastFrame = 0;
  let lastWidth = 0;
  let isMarquee = false;
  let stage = null;
  let tracks = [];
  let cycles = [0, 0];
  let offsets = [0, 0];
  let staggered = false;
  let velocity = 0;
  let resumeAt = 0;
  let dragging = false;
  let inViewport = true;
  let activePointer = null;
  let startX = 0;
  let lastX = 0;
  let lastMoveTime = 0;
  let dragMoved = false;
  let suppressClickUntil = 0;

  const wrap = (value, cycle) => (cycle > 0 ? ((value % cycle) + cycle) % cycle : 0);

  function renderTracks() {
    for (let i = 0; i < tracks.length; i++) {
      const pos = wrap(offsets[i], cycles[i]);
      tracks[i].style.transform = 'translate3d(' + (-pos).toFixed(2) + 'px, 0, 0)';
    }
  }

  function step(now) {
    rafId = 0;
    if (!isMarquee) return;
    const dt = lastFrame ? Math.min(0.05, Math.max(0, (now - lastFrame) / 1000)) : 0;
    lastFrame = now;
    if (dt > 0 && !dragging && inViewport && !document.hidden) {
      if (Math.abs(velocity) > 2) {
        const delta = velocity * dt;
        offsets[0] += delta;
        offsets[1] += delta;
        velocity *= Math.exp(-dt * 5.5);
      } else {
        velocity = 0;
        if (!reducedMotion.matches && now >= resumeAt) {
          const delta = BASE_SPEED * dt;
          offsets[0] += delta;
          offsets[1] += delta;
        }
      }
      renderTracks();
    }
    rafId = window.requestAnimationFrame(step);
  }

  function startLoop() {
    if (!rafId && isMarquee) {
      lastFrame = 0;
      rafId = window.requestAnimationFrame(step);
    }
  }

  function stopLoop() {
    if (rafId) {
      window.cancelAnimationFrame(rafId);
      rafId = 0;
    }
  }

  function measureSingleRowWidth() {
    const probe = document.createElement('div');
    probe.style.cssText = 'position:absolute;left:-99999px;top:0;visibility:hidden;display:flex;flex-wrap:nowrap;gap:.5rem;pointer-events:none;width:max-content;';
    for (const card of originals) probe.append(card.cloneNode(true));
    grid.append(probe);
    const width = probe.scrollWidth;
    probe.remove();
    return width;
  }

  function populateTrack(track, items, viewportWidth) {
    track.replaceChildren();
    for (const item of items) track.append(item);
    // Append one clone set first so we can measure exact cycle distance including CSS gap.
    const firstClones = items.map(item => {
      const clone = prepCard(item.cloneNode(true));
      clone.setAttribute('aria-hidden', 'true');
      for (const link of clone.querySelectorAll('a')) link.tabIndex = -1;
      return clone;
    });
    for (const clone of firstClones) track.append(clone);
    const cycleWidth = firstClones[0].offsetLeft - items[0].offsetLeft;
    if (cycleWidth <= 0) return 0;
    const totalCopies = Math.min(12, Math.max(3, Math.ceil((viewportWidth + cycleWidth * 2) / cycleWidth)));
    for (let c = 2; c < totalCopies; c++) {
      for (const item of items) {
        const clone = prepCard(item.cloneNode(true));
        clone.setAttribute('aria-hidden', 'true');
        for (const link of clone.querySelectorAll('a')) link.tabIndex = -1;
        track.append(clone);
      }
    }
    return cycleWidth;
  }

  function mountStatic() {
    stopLoop();
    isMarquee = false;
    stage = null;
    tracks = [];
    cycles = [0, 0];
    grid.classList.remove('is-marquee');
    grid.replaceChildren(...originals);
  }

  function mountMarquee(viewportWidth) {
    const prevRatios = [
      cycles[0] > 0 ? wrap(offsets[0], cycles[0]) / cycles[0] : 0,
      cycles[1] > 0 ? wrap(offsets[1], cycles[1]) / cycles[1] : 0,
    ];
    const rowItems = [[], []];
    originals.forEach((card, index) => rowItems[index % 2].push(card));

    const nextStage = document.createElement('div');
    nextStage.className = 'sponsor-marquee-stage';
    nextStage.tabIndex = 0;
    const heading = grid.closest('.sponsor-wall')?.querySelector('h2')?.textContent || '';
    nextStage.setAttribute('aria-label', lang === 'zh'
      ? heading + '双行循环展示，支持拖动或横向滚轮控制'
      : (heading ? heading + ': ' : '') + 'logos in two looping rows; drag or scroll horizontally to browse');

    const nextTracks = [0, 1].map(() => {
      const row = document.createElement('div');
      row.className = 'sponsor-marquee-row';
      const track = document.createElement('div');
      track.className = 'sponsor-marquee-track';
      row.append(track);
      nextStage.append(row);
      return track;
    });

    grid.classList.add('is-marquee');
    grid.replaceChildren(nextStage);

    const nextCycles = [
      populateTrack(nextTracks[0], rowItems[0], viewportWidth),
      populateTrack(nextTracks[1], rowItems[1], viewportWidth),
    ];
    if (nextCycles[0] <= 0 || nextCycles[1] <= 0) {
      mountStatic();
      return;
    }

    stage = nextStage;
    tracks = nextTracks;
    cycles = nextCycles;
    if (!staggered) {
      const avgCard = cycles[1] / Math.max(1, rowItems[1].length);
      offsets = [0, Math.round(avgCard * 0.55)];
      staggered = true;
    } else {
      offsets = [prevRatios[0] * cycles[0], prevRatios[1] * cycles[1]];
    }

    stage.addEventListener('pointerdown', e => {
      if (e.pointerType === 'mouse' && e.button !== 0) return;
      dragging = true;
      activePointer = e.pointerId;
      startX = lastX = e.clientX;
      lastMoveTime = performance.now();
      dragMoved = false;
      velocity = 0;
      stage.classList.add('is-dragging');
    });

    stage.addEventListener('pointermove', e => {
      if (!dragging || e.pointerId !== activePointer) return;
      const now = performance.now();
      const dx = e.clientX - lastX;
      if (!dragMoved && Math.abs(e.clientX - startX) >= 5) {
        dragMoved = true;
        try { stage.setPointerCapture(e.pointerId); } catch {}
      }
      if (dragMoved) {
        offsets[0] -= dx;
        offsets[1] -= dx;
        const dt = Math.max(4, now - lastMoveTime) / 1000;
        const instant = -dx / dt;
        velocity = velocity * 0.65 + instant * 0.35;
        renderTracks();
      }
      lastX = e.clientX;
      lastMoveTime = now;
    });

    const endDrag = e => {
      if (!dragging || e.pointerId !== activePointer) return;
      dragging = false;
      activePointer = null;
      stage.classList.remove('is-dragging');
      try { if (stage.hasPointerCapture(e.pointerId)) stage.releasePointerCapture(e.pointerId); } catch {}
      if (dragMoved) {
        suppressClickUntil = performance.now() + 260;
        resumeAt = performance.now() + 900;
        velocity = Math.max(-1400, Math.min(1400, velocity));
      } else {
        velocity = 0;
        // A click is the only thing that stops the drift; it holds the list still briefly.
        resumeAt = performance.now() + 5000;
      }
    };
    stage.addEventListener('pointerup', endDrag);
    stage.addEventListener('pointercancel', endDrag);

    stage.addEventListener('click', e => {
      if (performance.now() < suppressClickUntil) {
        e.preventDefault();
        e.stopPropagation();
      }
    }, true);
    stage.addEventListener('click', () => {
      if (performance.now() >= suppressClickUntil) resumeAt = performance.now() + 5000;
    });

    stage.addEventListener('wheel', e => {
      const horizontal = Math.abs(e.deltaX) > 0 && Math.abs(e.deltaX) >= Math.abs(e.deltaY) * 0.5;
      const shiftWheel = e.shiftKey && e.deltaY !== 0;
      if (!horizontal && !shiftWheel) return;
      e.preventDefault();
      const scale = e.deltaMode === 1 ? 24 : 1;
      const stepDelta = (horizontal ? e.deltaX : e.deltaY) * scale;
      offsets[0] += stepDelta;
      offsets[1] += stepDelta;
      velocity = 0;
      resumeAt = performance.now() + 1200;
      renderTracks();
    }, {passive: false});

    stage.addEventListener('keydown', e => {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      e.preventDefault();
      const delta = e.key === 'ArrowRight' ? 180 : -180;
      offsets[0] += delta;
      offsets[1] += delta;
      velocity = 0;
      resumeAt = performance.now() + 1400;
      renderTracks();
    });

    isMarquee = true;
    renderTracks();
    startLoop();
  }

  function updateLayout(force = false) {
    const viewportWidth = grid.clientWidth;
    if (!viewportWidth) return;
    if (!force && Math.abs(viewportWidth - lastWidth) < 2) return;
    lastWidth = viewportWidth;
    const singleRowWidth = measureSingleRowWidth();
    if (singleRowWidth <= viewportWidth) {
      if (isMarquee) mountStatic();
    } else {
      mountMarquee(viewportWidth);
    }
  }

  new IntersectionObserver(([entry]) => {
    inViewport = entry.isIntersecting;
  }, {threshold: 0.01}).observe(grid);

  if (typeof ResizeObserver === 'function') {
    let timer = 0;
    new ResizeObserver(() => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => updateLayout(false), 80);
    }).observe(grid.parentElement || grid);
  }

  updateLayout(true);
  if (document.fonts && document.fonts.ready) {
    document.fonts.ready.then(() => updateLayout(true));
  }
}

function scheduleSponsorMarquee() {
  const walls = [...document.querySelectorAll('.sponsor-wall')];
  if (!walls.length) return;
  const start = wall => initSponsorMarquee(wall.querySelector('.sponsor-grid'));
  if (typeof IntersectionObserver !== 'function') {
    walls.forEach(start);
    return;
  }
  const observer = new IntersectionObserver(entries => {
    if (entries.some(entry => entry.isIntersecting)) {
      observer.disconnect();
      walls.forEach(start);
    }
  }, {rootMargin: '350px 0px'});
  walls.forEach(wall => observer.observe(wall));
}

// --- deploy/src/js/chrome.mjs ---
/*
 * 【模块职责】页面外壳交互、公告弹窗、提示词复制、滚动定位与埋点（chrome.mjs）
 * 【设计意图】把导航栏、阶段新闻弹窗、参与指南锚点、Sticky Masthead 高度同步、目录 Section Spy、
 *            快捷键（`/` 搜索、`Esc` 关闭）与点击统计全部收拢为独立壳层模块，避免污染业务状态。
 * 【核心实现】导出 `initNavMenu`、`initStageDialogs`、`initPromptControls`、`initAvatarFallbacks`、
 *            `initDesktopChrome` 与同步读取 `document.currentScript` 的 `initClickTracker`。
 */


function initNavMenu() {
  if (!dom.menu || !dom.navigation) return;
  dom.menu.addEventListener('click', () => {
    dom.menu.setAttribute('aria-expanded', String(dom.navigation.classList.toggle('expanded')));
  });
  dom.navigation.addEventListener('click', () => {
    dom.navigation.classList.remove('expanded');
    dom.menu.setAttribute('aria-expanded', 'false');
  });
}

function initStageDialogs() {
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

function initPromptControls() {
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

function initAvatarFallbacks() {
  for (const img of document.querySelectorAll('.author-avatar img')) {
    img.addEventListener('error', () => img.remove());
  }
}

// Orientation and hand feel: sticky masthead state, section spy, back-to-top, segment pills, dialogs, keys.
function initDesktopChrome() {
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

function initClickTracker() {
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

// --- deploy/src/js/donations.mjs ---
/*
 * 【模块职责】社区捐赠公开区块的渐进增强（donations.mjs）
 * 【设计意图】服务端只渲染每个标签页的第一页；脚本负责 tab 切换、按页追加、昵称检索，
 *            这样首页 HTML 不会随捐赠条数线性变长，列表在固定高度的容器里滚动。
 * 【核心实现】导出 `initDonations()`：读取 `data-donations-api` 拉取下一页，
 *            把 `html` 追加到 `[data-donations-list]`，并同步计数、空态与「加载更多」按钮。
 */

const SEARCH_DELAY = 250;

function initDonations() {
  const root = document.getElementById('donations');
  if (!root) return;

  const tabs = [...root.querySelectorAll('[data-donations-tab]')];
  const panels = [...root.querySelectorAll('[data-donations-panel]')];
  if (!tabs.length || !panels.length) return;

  const show = (key) => {
    for (const panel of panels) panel.hidden = panel.dataset.donationsPanel !== key;
    for (const tab of tabs) tab.setAttribute('aria-pressed', String(tab.dataset.donationsTab === key));
  };
  for (const tab of tabs) tab.addEventListener('click', () => show(tab.dataset.donationsTab));
  show(tabs[0].dataset.donationsTab);

  const endpoint = root.dataset.donationsApi;
  if (!endpoint) return;

  const panelOf = (tab) => panels.find((panel) => panel.dataset.donationsPanel === tab) || null;

  const apply = (panel, data, append) => {
    if (!panel) return;
    const list = panel.querySelector('[data-donations-list]');
    const empty = panel.querySelector('[data-donations-empty]');
    const count = panel.querySelector('[data-donations-count]');
    const more = panel.querySelector('[data-donations-more]');
    if (!list || !empty || !count || !more) return;
    if (append) list.insertAdjacentHTML('beforeend', data.html);
    else list.innerHTML = data.html;
    list.hidden = data.empty;
    empty.hidden = !data.empty;
    const title = empty.querySelector('[data-donations-empty-title]');
    const text = empty.querySelector('[data-donations-empty-text]');
    if (title) title.textContent = data.empty_title;
    if (text && text.firstChild) text.firstChild.textContent = `${data.empty_text} `;
    count.textContent = data.count_label;
    more.dataset.page = String(data.page);
    more.textContent = data.more_label || '';
    more.hidden = !data.more_label;
    more.disabled = false;
  };

  const request = async (tab, page, query, signal) => {
    const url = new URL(endpoint, document.baseURI);
    url.searchParams.set('tab', tab);
    url.searchParams.set('page', String(page));
    if (query) url.searchParams.set('q', query);
    try {
      const response = await fetch(url, {signal, headers: {'Accept': 'application/json'}});
      return response.ok ? await response.json() : null;
    } catch (error) {
      return null;
    }
  };

  for (const more of root.querySelectorAll('[data-donations-more]')) {
    more.addEventListener('click', async () => {
      const tab = more.dataset.tab;
      more.disabled = true;
      const data = await request(tab, Number(more.dataset.page || '1') + 1, '');
      if (!data) {
        more.disabled = false;
        return;
      }
      apply(panelOf(tab), data, true);
    });
  }

  const input = root.querySelector('#donations-q');
  const all = panelOf('all');
  if (!input || !all) return;
  let controller = null;
  let timer = 0;
  const search = async () => {
    if (controller) controller.abort();
    controller = new AbortController();
    const data = await request('all', 1, input.value.trim(), controller.signal);
    if (!data || controller.signal.aborted) return;
    apply(all, data, false);
    const scroll = all.querySelector('[data-donations-scroll]');
    if (scroll) scroll.scrollTop = 0;
  };
  input.addEventListener('input', () => {
    clearTimeout(timer);
    timer = setTimeout(search, SEARCH_DELAY);
  });
}

// --- deploy/src/js/main.mjs ---
/*
 * 【模块职责】应用启动总编排与周期概览状态同步器（main.mjs）
 * 【设计意图】作为 ES Module 依赖图的唯一根节点，统一编排初始化顺序（先 `initDomRefs()` 再按序启动各模块），
 *            确保不会出现旧单文件中“声明与执行穿插”的时序隐患。
 * 【核心实现】导出 `loadStatus()`（拉取 `/api/overview`、检测 `catalogue_revision` 变更并分发刷新各面板）
 *            与 `bootstrap()`（全站初始化、120 秒轮询与切回前台 30 秒节流刷新）。
 */


async function loadStatus() {
  if (appState.loading || document.hidden) return;
  appState.loading = true;
  const request = new AbortController();
  const timeout = window.setTimeout(() => request.abort(), 30000);
  try {
    const params = new URLSearchParams({lang});
    const knownTracks = appState.cachedTracksRevision || appState.cachedRevision;
    if (knownTracks) params.set('known_tracks', knownTracks);
    const response = await fetch('api/overview?' + params, {signal: request.signal});
    if (!response.ok) throw new Error('Status request failed');
    const data = await response.json();
    appState.lastOverviewAt = Date.now();
    const { counts, results, desk, lpf_record, catalogue_revision } = data;
    if (appState.lastGaps !== null && appState.cachedRevision !== catalogue_revision) {
      window.location.reload();
      return;
    }
    appState.cachedRevision = catalogue_revision;
    const pageRevision = document.querySelector('meta[name="catalogue-revision"]')?.content;
    // The staging public data snapshot and the read-only Git mirror refresh separately.
    const independentSnapshot = document.querySelector('meta[name="goldbach-public-snapshot"]')?.content === 'independent';
    if (!independentSnapshot && pageRevision && catalogue_revision && pageRevision !== catalogue_revision) {
      window.location.reload();
      return;
    }
    renderExponent(lpf_record);
    setLive(document.getElementById('hero-available'), data.available.toLocaleString(locale));
    const latest = results[0];
    document.getElementById('news-verdict').textContent = latest
      ? latest.lemma_id + (latest.kind && latest.kind !== 'prove' ? ' · ' + latest.kind : '') + ' · ' + (latest.verdict === 'ACCEPTED' ? strings.accepted : strings.rejected)
      : strings.noRecords;
    updateRouteActivity(data.panel_counts);
    if (data.tracks) appState.overviewTracks = data.tracks;
    if (data.tracks_revision) appState.cachedTracksRevision = data.tracks_revision;
    appState.researchMap.update(appState.overviewTracks, data.route_counts, counts.published);
    renderProgramCounts(data.program_counts);
    if (appState.lastGaps === null) {
      const requested = new URLSearchParams(window.location.search).get('lemma');
      if (requested) openGap(requested);
    }
    appState.lastGaps = true;
    dom.lemmaSearch.disabled = false;
    dom.lemmaState.disabled = false;
    for (const name of ['accepted', 'open', 'published', 'attempts']) {
      setLive(document.getElementById('count-' + name), counts[name].toLocaleString(locale), counts[name]);
    }
    const proofProgress = document.getElementById('proof-progress');
    if (proofProgress) {
      proofProgress.max = Math.max(1, counts.published);
      proofProgress.value = counts.accepted;
      document.getElementById('proof-progress-caption').textContent =
        counts.accepted.toLocaleString(locale) + ' / ' + counts.published.toLocaleString(locale);
      proofProgress.closest('.target-progress')?.toggleAttribute('data-empty', counts.accepted === 0);
    }
    appState.latestRecordKey = latest ? latest.run_id + '/' + latest.run_attempt : '';
    if (appState.recordVisible && (!appState.recordLoaded || (appState.currentRecordPage === 1 && appState.displayedHead !== appState.latestRecordKey))) {
      loadRecordPage(1);
    }
    renderDesk(desk);
  } catch {
    renderExponent(null);
    if (appState.lastGaps === null) {
      dom.lemmaRows.replaceChildren(messageRow(strings.failure, anchor(strings.published, repository + '/blob/main/research/' + (topic ? 'problems.json' : 'gaps.json'))));
      dom.lemmaSearch.disabled = true;
      dom.lemmaState.disabled = true;
    }
    renderDesk(null);
  } finally {
    window.clearTimeout(timeout);
    appState.loading = false;
  }
}

function bootstrap() {
  initLatexAssets();
  initDomRefs();
  initNavMenu();
  initTasks();
  initRankings();
  initRecords();
  initDonations();
  initStageDialogs();
  appState.researchMap = createResearchMap();
  initPromptControls();
  initAvatarFallbacks();
  scheduleSponsorMarquee();
  initDesktopChrome();
  initClickTracker();
  for (const el of document.querySelectorAll('.topic-formula, .problem-formula')) {
    renderMathIn(el, { wholeFormula: true });
  }
  for (const el of document.querySelectorAll('body[data-problem] .brand .wordmark')) {
    renderMathIn(el, { wholeFormula: true, inlineOnly: true });
  }
  for (const sel of ['.hero', '.method-note', '#roadmap']) {
    for (const el of document.querySelectorAll(sel)) renderMathIn(el);
  }
  for (const el of document.querySelectorAll('.map-programs')) {
    renderMathIn(el, { inlineOnly: true });
  }

  loadStatus();
  window.setInterval(loadStatus, 120000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && Date.now() - appState.lastOverviewAt >= OVERVIEW_MIN_INTERVAL) {
      loadStatus();
    }
  });
}

if (typeof document !== 'undefined') {
  bootstrap();
}

})();
