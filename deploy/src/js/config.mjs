/*
 * 【模块职责】全局配置、双语文案与静态常量表（config.mjs）
 * 【设计意图】将语言识别、接口常量、分页大小、中英文 UI 文案和 Harness 显示名集中为无副作用叶子模块，
 *            使所有业务模块和 Node 单元测试都能安全 import，而无需依赖真实浏览器 DOM。
 * 【核心实现】导出 lang / locale / topic / guideUrl / claimCommand / repository / 分页常量 /
 *            Intl 时间格式化器 / strings 双语文案对象 / harnessLabels 工具名映射表。
 */

const docLang = typeof document !== 'undefined' ? (document.documentElement?.lang || 'en') : 'en';
export const lang = docLang.startsWith('zh') ? 'zh' : 'en';
export const locale = docLang || (lang === 'zh' ? 'zh-CN' : 'en-US');

export const topic = typeof document !== 'undefined' ? document.body?.dataset?.problem : undefined;
const deskSlug = topic || 'goldbach';
export const problemFlag = topic ? ' --problem ' + topic : '';
const siteBase = (() => {
  if (typeof window !== 'undefined' && window.location?.origin) {
    const pathname = window.location.pathname || '/';
    const idx = topic ? pathname.indexOf('/problems/' + topic) : -1;
    const rootPath = idx >= 0 ? pathname.slice(0, idx + 1) : (pathname.startsWith('/goldbach/') ? '/goldbach/' : '/');
    return window.location.origin + rootPath;
  }
  return 'https://www.goldbach.tech/';
})();
export const guideUrl = siteBase + (topic ? 'problems/' + topic + '/' : '') +
  (lang === 'zh' ? 'join-zh.txt' : 'join.txt');
export const prepareCommand = 'goldbach-cli prepare' + problemFlag;
export const claimCommand = 'goldbach-cli claim' + problemFlag;
export const repository = 'https://github.com/CGandGameEngineLearner/goldbach-proofs';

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

export const RANKINGS_BATCH = 12;
export const PAGE_SIZE = 24;
export const ACTIVITY_PAGE_SIZE = 9;
export const RECORD_PAGE_SIZE = 5;
export const OVERVIEW_MIN_INTERVAL = 30000;

export const eventTime = new Intl.DateTimeFormat(locale, { dateStyle: 'medium', timeStyle: 'short' });
export const relativeTime = new Intl.RelativeTimeFormat(locale, { numeric: 'auto' });

export const strings = {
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

export const harnessLabels = {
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
