'use strict';
// Generated from ES Modules in deploy/src/js/ by tools/build_assets.py — do not edit directly.
(() => {

const _EMBEDDED_LATEX_VERSIONS = {"css":"5a254d59","js":"36017b48"};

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

// --- deploy/src/js/latex-boot.mjs ---
/*
 * 【模块职责】猜想目录页等独立页面的轻量 LaTeX 引导脚本（latex-boot.mjs）
 * 【设计意图】复用 `latex.mjs` 单一真源，在不引入完整 `site.js` 业务代码的页面（如 `/problems/` 目录页）
 *            按需懒加载 KaTeX 并渲染公式卡片与标题/描述中的标准 LaTeX 定界符。
 * 【核心实现】同步记录 `document.currentScript` 后，在 DOM 就绪时扫描 `<main>` 区域渲染数学公式。
 */


function bootDirectoryLatex() {
  const main = document.querySelector('main');
  if (!main) return;
  for (const el of main.querySelectorAll('.problem-formula, .topic-formula')) {
    renderMathIn(el, { wholeFormula: true });
  }
  for (const el of main.querySelectorAll('h1, h2, p')) {
    renderMathIn(el, { inlineOnly: true });
  }
}

if (typeof document !== 'undefined') {
  initLatexAssets();
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bootDirectoryLatex, { once: true });
  } else {
    bootDirectoryLatex();
  }
}

})();
