/* Contributor share card: drawn in the browser on a <canvas> and exported as PNG.
 *
 * The server only returns data from GET api/share-card (identity-gated); nothing is
 * rendered server-side. The QR matrices come from deploy/qr.py matrix_payload().
 */
(function () {
  'use strict';

  const script = document.currentScript;
  const siteScript = script?.dataset?.siteScript || script?.src;
  const BASE = siteScript ? new URL('.', new URL(siteScript, document.baseURI)).href : '';
  const W = 900, SCALE = 2;
  const C = {blue: '#204136', gold: '#e3c580', goldRing: '#e9ca87'};
  const SERIF = '"Iowan Old Style","Palatino Linotype","Book Antiqua",Georgia,"Noto Serif CJK SC","Songti SC",SimSun,serif';
  const SANS = 'system-ui,-apple-system,"Segoe UI","Noto Sans CJK SC","Microsoft YaHei",sans-serif';
  const MONO = '"SFMono-Regular",Consolas,"Liberation Mono",monospace';
  const NO_LINE_START = '，。、！？；：）】》”’%…';
  const RARITY_ORDER = ['UR', 'SSR', 'SR', 'R', 'N'];
  const RARITY_STYLES = {
    UR: {bg1: '#7e1938', bg2: '#c13853', stroke: '#f3cb72', ink: '#fff6d6', softBg: '#f9e6ea', softInk: '#8d1f40'},
    SSR: {bg1: '#9f5d10', bg2: '#d49022', stroke: '#f6d984', ink: '#fffdf2', softBg: '#fbf1d7', softInk: '#8c510a'},
    SR: {bg1: '#3f2e78', bg2: '#6449ad', stroke: '#cbb8f5', ink: '#f8f4ff', softBg: '#efeafd', softInk: '#473387'},
    R: {bg1: '#155c51', bg2: '#227c6e', stroke: '#8fd5c4', ink: '#edfcf8', softBg: '#e1f2ee', softInk: '#155c51'},
    N: {bg1: '#526261', bg2: '#6b7c7a', stroke: '#b9c6c4', ink: '#f7faf9', softBg: '#eaece9', softInk: '#4d5c5b'},
  };

  const font = (size, family, weight, style) => `${style || 'normal'} ${weight || 400} ${size}px ${family}`;

  function roundRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    if (ctx.roundRect) { ctx.roundRect(x, y, w, h, r); return; }
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  }

  function panel(ctx, x, y, w, h, fill, stroke, radius) {
    roundRect(ctx, x, y, w, h, radius === undefined ? 12 : radius);
    ctx.fillStyle = fill;
    ctx.fill();
    if (stroke) { ctx.lineWidth = 1; ctx.strokeStyle = stroke; ctx.stroke(); }
  }

  function text(ctx, value, x, top, fnt, color, align) {
    ctx.font = fnt;
    ctx.fillStyle = color;
    ctx.textAlign = align || 'left';
    ctx.textBaseline = 'alphabetic';
    ctx.fillText(value, x, top + parseFloat(fnt.match(/([\d.]+)px/)[1]) * 0.86);
    return ctx.measureText(value).width;
  }

  function width(ctx, value, fnt) {
    ctx.font = fnt;
    return ctx.measureText(value).width;
  }

  function fit(ctx, value, fnt, max) {
    if (width(ctx, value, fnt) <= max) return value;
    let cut = value;
    while (cut && width(ctx, cut + '…', fnt) > max) cut = cut.slice(0, -1);
    return cut + '…';
  }

  /* Split runs into breakable tokens: Latin words stay together, CJK breaks per character. */
  function tokens(runs) {
    const out = [];
    for (const run of runs) {
      let word = '';
      for (const ch of run.text) {
        if (/[A-Za-z0-9@._+\-]/.test(ch)) { word += ch; continue; }
        if (word) { out.push(Object.assign({}, run, {text: word})); word = ''; }
        out.push(Object.assign({}, run, {text: ch}));
      }
      if (word) out.push(Object.assign({}, run, {text: word}));
    }
    return out;
  }

  /* Greedy wrap. `groups` are arrays of runs that prefer to stay on one line (a phrase),
     so the headline breaks at phrase boundaries and only splits inside a phrase when it cannot fit. */
  function wrap(ctx, groups, max) {
    const lines = [[]];
    let line = lines[0];
    let used = 0;
    const nextLine = () => { lines.push([]); used = 0; return lines[lines.length - 1]; };
    for (const group of groups) {
      const items = tokens(group).flatMap(t => width(ctx, t.text, t.font) <= max ? [t] :
        Array.from(t.text, text => ({...t, text})));
      let groupWidth = 0;
      for (const item of items) groupWidth += width(ctx, item.text, item.font);
      if (line.length && used + groupWidth > max) line = nextLine();
      for (const token of items) {
        const w = width(ctx, token.text, token.font);
        if (used + w > max && line.length && !NO_LINE_START.includes(token.text)) {
          line = nextLine();
          if (token.text === ' ') continue;
        }
        line.push(token);
        used += w;
      }
    }
    return lines;
  }

  function drawLines(ctx, lines, x, top, lineHeight) {
    let y = top;
    for (const line of lines) {
      let cursor = x;
      for (const token of line) {
        ctx.font = token.font;
        ctx.fillStyle = token.color;
        ctx.textAlign = 'left';
        ctx.textBaseline = 'alphabetic';
        ctx.fillText(token.text, cursor, y + token.size * 0.86);
        cursor += ctx.measureText(token.text).width;
      }
      y += lineHeight;
    }
  }

  function loadImage(url, crossOrigin) {
    return new Promise((resolve, reject) => {
      const image = new Image();
      if (crossOrigin) image.crossOrigin = 'anonymous';
      image.onload = () => resolve(image);
      image.onerror = () => reject(new Error('image_load_failed'));
      image.src = url;
    });
  }

  /* Packed matrix from deploy/qr.py matrix_payload(): row-major, most significant bit first. */
  function drawQr(ctx, packed, size, cx, top, box) {
    const bytes = Uint8Array.from(atob(packed), ch => ch.charCodeAt(0));
    const quiet = 4;
    const step = Math.max(1, Math.floor(box / (size + 2 * quiet)));
    const side = (size + 2 * quiet) * step;
    const left = Math.round(cx - side / 2);
    ctx.fillStyle = '#ffffff';
    ctx.fillRect(left, top, side, side);
    ctx.fillStyle = '#0b3431';
    for (let row = 0; row < size; row += 1) {
      for (let column = 0; column < size; column += 1) {
        const index = row * size + column;
        if (bytes[index >> 3] & (0x80 >> (index & 7))) {
          ctx.fillRect(left + (column + quiet) * step, top + (row + quiet) * step, step, step);
        }
      }
    }
  }

  function avatar(ctx, image, initial, cx, cy, r) {
    ctx.save();
    ctx.beginPath();
    ctx.arc(cx, cy, r, 0, Math.PI * 2);
    ctx.closePath();
    ctx.fillStyle = C.blue;
    ctx.fill();
    if (image) {
      ctx.clip();
      const side = Math.min(image.naturalWidth, image.naturalHeight);
      ctx.drawImage(image, (image.naturalWidth - side) / 2, (image.naturalHeight - side) / 2, side, side,
        cx - r, cy - r, r * 2, r * 2);
      ctx.restore();
    } else {
      ctx.restore();
      text(ctx, initial, cx, cy - 19, font(38, SERIF, 700), C.gold, 'center');
    }
    ctx.beginPath();
    ctx.arc(cx, cy, r, 0, Math.PI * 2);
    ctx.lineWidth = 2;
    ctx.strokeStyle = C.goldRing;
    ctx.stroke();
  }

  // Wireframe surface in the header. All coordinates are in export pixels.
  function sky(ctx) {
    const {sin, cos, exp, PI} = Math;
    const gradient = (g, colors) => {
      colors.forEach((color, i) => g.addColorStop(i / (colors.length - 1), color));
      return g;
    };
    const glow = (x, y, r, ...colors) => {
      ctx.fillStyle = gradient(ctx.createRadialGradient(x, y, 0, x, y, r), colors);
      ctx.fillRect(x - r, y - r, 2 * r, 2 * r);
    };
    ctx.save();
    roundRect(ctx, 0, 0, W, 425, 0);
    ctx.clip();
    ctx.fillStyle = '#0b3431';
    ctx.fillRect(0, 0, W, 425);
    glow(680, 260, 480, '#256d59', '#0b3431');
    ctx.strokeStyle = '#e6d19755';
    ctx.lineWidth = 1;
    for (const r of [86, 138, 145, 211]) {
      ctx.beginPath();
      ctx.arc(709, 184, r, 0, 2 * PI);
      ctx.stroke();
    }
    ctx.beginPath();
    ctx.ellipse(709, 184, 269, 74, -0.49, 0, 2 * PI);
    for (let i = 0; i < 120; i++) {
      const a = i * PI / 60, r = i % 5 ? 146 : 142;
      ctx.moveTo(709 + r * cos(a), 184 + r * sin(a));
      ctx.lineTo(709 + 151 * cos(a), 184 + 151 * sin(a));
    }
    ctx.stroke();
    glow(709, 184, 137, '#ffd796a0', '#f7bd6025', '#e9aa5200');
    const star = (x, y, r) => {
      ctx.fillStyle = '#ffedb5';
      ctx.beginPath();
      ctx.moveTo(x, y - r);
      for (const [dx, dy] of [[.74, 0], [0, 1], [-.74, 0], [0, -1]]) {
        ctx.quadraticCurveTo(x, y, x + dx * r, y + dy * r);
      }
      ctx.fill();
    };
    for (let i = 1; i < 200; i++) {
      const x = 440 + (i * i * 71 % 461), y = i * 127 % 389;
      if (i % 29) {
        ctx.fillStyle = '#fff6c692';
        ctx.fillRect(x, y, 1.5, 1.5);
      } else star(x, y, 8);
    }
    const hill = t => exp(-t * t);
    function point(u, v) {
      return [u + v * (35 * sin(u / 93 + 1) + 14) + v * v * 20,
        343 - 142 * hill((u - 709 - 58 * v) / 86) * (1 - .64 * v)
        - 66 * hill((u - 527 + 86 * v) / 63) - 70 * hill((u - 935 + 100 * v) / 80)
        + 17 * sin(u / 55 + 2 * v) + 111 * v + 12 * sin(u / 41 - 5 * v) * v];
    }
    const mesh = gradient(ctx.createLinearGradient(0, 190, 0, 450),
      ['#fff2b1', '#edbd62', '#7ec8a0', '#2f9685']);
    for (let i = 0; i <= 50; i++) {
      ctx.globalAlpha = .9 - .73 * i / 50;
      ctx.strokeStyle = i ? mesh : '#ffe19b';
      ctx.lineWidth = i ? 1 : 2.1;
      ctx.beginPath();
      for (let u = 360; u < 1000; u += 4) ctx.lineTo(...point(u, i / 50));
      ctx.stroke();
    }
    ctx.globalAlpha = .5;
    for (let u = 360; u < 1000; u += 10) {
      ctx.beginPath();
      for (let i = 0; i <= 45; i++) ctx.lineTo(...point(u, i / 45));
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
    for (const u of [528, 632, 708, 816, 879]) {
      const [x, y] = point(u, 0);
      glow(x, y, 28, '#ffd796cf', '#e9aa5200');
      star(x, y, u === 708 ? 23 : 6);
    }
    ctx.fillStyle = gradient(ctx.createLinearGradient(425, 0, 585, 0), ['#0b3431', '#0b343100']);
    ctx.fillRect(0, 0, 585, 425);
    ctx.restore();
  }

  function laurels(ctx) {
    ctx.fillStyle = '#f9cf79';
    for (const side of [-1, 1]) {
      for (let i = 0; i < 6; i++) {
        const x = 170 + side * (94 - i * i * .89), y = 467 + i * 10;
        for (const lean of [-.5, .55]) {
          ctx.beginPath();
          ctx.ellipse(x + side * lean * 6, y, 2.1, 6.7, side * (lean + i * .13), 0, 2 * Math.PI);
          ctx.fill();
        }
      }
    }
  }

  function drawRarityBadge(ctx, rarity, x, y, w, h, radius) {
    const style = RARITY_STYLES[rarity];
    if (!style) return;
    const grad = ctx.createLinearGradient(x, y, x + w, y + h);
    grad.addColorStop(0, style.bg1);
    grad.addColorStop(1, style.bg2);
    roundRect(ctx, x, y, w, h, radius === undefined ? 7 : radius);
    ctx.fillStyle = grad;
    ctx.fill();
    ctx.lineWidth = 1.4;
    ctx.strokeStyle = style.stroke;
    ctx.stroke();
    if (rarity === 'UR' || rarity === 'SSR') {
      ctx.fillStyle = '#fff8d655';
      ctx.fillRect(x + 6, y + 2, Math.max(0, w - 12), 2);
    }
    const size = h >= 36 ? 18 : 16;
    text(ctx, rarity, x + w / 2, y + Math.round((h - size) / 2) + 1, font(size, SANS, 800), style.ink, 'center');
  }

  async function render(canvas, data, options = {}) {
    const opts = options;
    const ctx = canvas.getContext('2d');
    const zh = data.lang === 'zh';
    const tr = (cn, en) => zh ? cn : en;
    const sans = (size, weight) => font(size, SANS, weight);
    const serif = size => font(size, SERIF, 700);
    const ink = '#092f30', gold = '#ffdf93', amber = '#a66618', cream = '#fff9e9';
    const news = data.achievements.map(item => {
      const lines = (value, size, weight, color) => wrap(ctx,
        [[{text: value, size, font: sans(size, weight), color}]], 648);
      return {date: item.date.slice(5).replace('-', '.'), title: lines(item.title, 24, 700, ink),
        detail: lines(item.detail, 21, 400, '#415555')};
    });
    const lemmas = data.lemmas;
    const isRarity = value => typeof value === 'string' && Object.prototype.hasOwnProperty.call(RARITY_STYLES, value);
    const cardCounts = (data.card_summary && data.card_summary.counts) || {};
    const cardTiers = RARITY_ORDER.filter(tier => {
      const count = Number(cardCounts[tier] || 0);
      return Number.isFinite(count) && count > 0;
    });
    const hasCards = cardTiers.length > 0;
    const highestCard = (data.card_summary && isRarity(data.card_summary.highest_rarity))
      ? data.card_summary.highest_rarity : (cardTiers[0] || null);
    const cardStripY = 620;
    const lemmasY = hasCards ? 720 : 638;
    const newsY = lemmasY + (lemmas.length ? 92 + lemmas.length * 63 : 0);
    const overviewY = newsY + 62 + news.reduce((sum, item) =>
      sum + item.title.length * 35 + item.detail.length * 34 + 35, 0);
    const footerY = overviewY + 105;
    const H = footerY + 238;
    canvas.width = W * SCALE;
    canvas.height = H * SCALE;
    ctx.setTransform(SCALE, 0, 0, SCALE, 0, 0);
    ctx.fillStyle = '#fbf9f2';
    ctx.fillRect(0, 0, W, H);
    const logo = opts.logoImage || (opts.logoUrl ? await loadImage(opts.logoUrl) : null);
    // The avatar is loaded in the browser with CORS so the exported PNG stays readable.
    // Zhihu first, then the GitHub avatar of the linked account, then the name initial.
    let photo = null;
    if (opts.allowRemoteAvatar !== false) {
      const candidates = [];
      if (data.profile.avatar_url) candidates.push(data.profile.avatar_url);
      if (/^[1-9][0-9]{0,19}$/.test(String(data.profile.github_id || ''))) {
        candidates.push('https://avatars.githubusercontent.com/u/' + data.profile.github_id + '?s=192&v=4');
      }
      for (const url of candidates) {
        photo = await loadImage(url, true).catch(() => null);
        if (photo) break;
      }
    }

    sky(ctx);
    avatar(ctx, logo, 'G', 88, 72, 32);
    text(ctx, 'OurGoldbachProofs', 136, 41, serif(31), cream);
    text(ctx, tr('数学猜想协作平台', 'Open Conjecture Platform'), 136, 82, sans(18), '#bddcd1');
    panel(ctx, 690, 52, 154, 40, '#103e37', '#988954', 22);
    const date = new Date(data.generated_at * 1000 + 8 * 3600000).toISOString().slice(0, 10);
    text(ctx, date.replaceAll('-', '.'), 767, 61, font(21, MONO, 700), cream, 'center');
    text(ctx, tr('我的全站战绩', 'My global record'), 54, 145, serif(zh ? 66 : 49), '#ffedba');
    avatar(ctx, photo, data.profile.initial, 99, 295, 43);
    const label = (value, x, y, f, color, max, align) =>
      text(ctx, fit(ctx, value, f, max), x, y, f, color, align);
    label(data.profile.name, 160, 258, sans(36, 700), cream, 342);
    label('@' + data.profile.handle, 160, 306, sans(22), '#bddcd1', 320);
    const n = data.desk_count;
    const start = tr('我和 Agent 在 ', 'My agent and I joined ');
    let x = 54 + text(ctx, start, 54, 364, sans(24), cream);
    x += text(ctx, String(n), x, 361, serif(28), gold);
    text(ctx, tr(' 个研究台并肩解题', n === 1 ? ' desk' : ' desks'), x, 364, sans(24), cream);

    ctx.fillStyle = '#082f2c';
    ctx.fillRect(0, 425, W, 170);
    ctx.fillStyle = '#b48b43';
    ctx.fillRect(0, 591, W, 4);
    laurels(ctx);
    ctx.fillStyle = '#315346';
    for (const x of [310, 590]) ctx.fillRect(x, 452, 1, 108);
    data.stats.forEach(({label: title, value}, i) => {
      const center = 170 + 280 * i, max = i ? 248 : 152;
      let size = 60;
      while (size > 18 && width(ctx, value, serif(size)) > max) size -= 2;
      label(value, center, 459 + (60 - size) * .86, serif(size), i ? cream : gold, max, 'center');
      text(ctx, title, center, 532, sans(23), '#bddcd1', 'center');
    });

    function heading(value, y, book) {
      ctx.strokeStyle = amber;
      ctx.lineWidth = 2;
      ctx.beginPath();
      if (book) {
        for (const sign of [-1, 1]) {
          ctx.moveTo(71, y + 6);
          ctx.quadraticCurveTo(71 + sign * 7, y + 2, 71 + sign * 14, y + 4);
          ctx.lineTo(71 + sign * 14, y + 25);
          ctx.quadraticCurveTo(71 + sign * 7, y + 23, 71, y + 27);
          ctx.lineTo(71, y + 6);
        }
      } else {
        for (const [x, dy] of [[71,1],[82,5],[81,19],[71,29],[61,19],[60,5],[71,1]]) ctx.lineTo(x, y + dy);
        ctx.moveTo(65, y + 13);
        ctx.lineTo(70, y + 18);
        ctx.lineTo(78, y + 9);
      }
      ctx.stroke();
      text(ctx, value, 101, y, sans(30, 700), ink);
    }
    if (hasCards) {
      panel(ctx, 54, cardStripY, 792, 72, '#f3eee0', '#dec996', 12);
      text(ctx, '✦', 74, cardStripY + 24, sans(20, 700), '#c08620');
      const deckHeading = tr('开卡战绩', 'Card deck');
      const headW = text(ctx, deckHeading, 98, cardStripY + 24, sans(20, 700), '#8f5610');
      const startX = Math.max(198, Math.round(98 + headW + 22));
      const maxRight = 828;
      let badgeW = 54, countSize = 19, gap = 12;
      const measurePills = () => cardTiers.map(tier => {
        const countStr = '×' + Number(cardCounts[tier] || 0).toLocaleString('en-US');
        const cw = Math.ceil(width(ctx, countStr, font(countSize, MONO, 700)));
        return {tier, countStr, pw: badgeW + cw + 20};
      });
      let pills = measurePills();
      const totalWidth = () => pills.reduce((sum, p) => sum + p.pw, 0) + gap * Math.max(0, pills.length - 1);
      if (startX + totalWidth() > maxRight) {
        badgeW = 46; countSize = 16; gap = 8;
        pills = measurePills();
      }
      let cursor = startX;
      for (const pill of pills) {
        const style = RARITY_STYLES[pill.tier];
        if (cursor + pill.pw > maxRight) break;
        panel(ctx, cursor, cardStripY + 18, pill.pw, 36, style.softBg, style.stroke, 8);
        drawRarityBadge(ctx, pill.tier, cursor + 2, cardStripY + 20, badgeW, 32, 6);
        text(ctx, pill.countStr, cursor + badgeW + 10, cardStripY + 26 + (19 - countSize) * 0.4,
          font(countSize, MONO, 700), style.softInk);
        cursor += pill.pw + gap;
      }
      if (highestCard === 'UR' || highestCard === 'SSR') {
        const crownText = tr('最高 ' + highestCard, 'Best ' + highestCard);
        const crownW = Math.ceil(width(ctx, crownText, sans(17, 700))) + 24;
        if (cursor + crownW + 8 <= maxRight) {
          const style = RARITY_STYLES[highestCard];
          const cx = maxRight - crownW;
          panel(ctx, cx, cardStripY + 20, crownW, 32, '#fffaf0', style.stroke, 16);
          text(ctx, crownText, cx + crownW / 2, cardStripY + 27, sans(17, 700), style.softInk, 'center');
        }
      }
    }
    if (lemmas.length) {
      const formatPoints = value => {
        const num = Number(value);
        if (!Number.isFinite(num)) return String(value ?? '');
        const formatted = num.toLocaleString('en-US', {maximumFractionDigits: 2});
        return (num > 0 ? '+' : '') + formatted + tr(' 分', ' pts');
      };
      heading(tr('我的最佳战绩', 'My top proofs'), lemmasY);
      text(ctx, tr('获得积分', 'Points'), 846, lemmasY + 4, sans(19), '#506564', 'right');
      lemmas.forEach((item, i) => {
        const y = lemmasY + 65 + i * 63;
        const rarity = isRarity(item.rarity) ? item.rarity : null;
        if (rarity) {
          drawRarityBadge(ctx, rarity, 54, y, 64, 38, 7);
          panel(ctx, 126, y, 136, 38, '#e2eee6', null, 6);
          label(item.desk, 194, y + 8, sans(18), ink, 128, 'center');
          label(item.brief || item.id, 276, y + 5, sans(23), ink, 410);
        } else {
          panel(ctx, 54, y, 150, 38, '#e2eee6', null, 6);
          label(item.desk, 129, y + 8, sans(18), ink, 142, 'center');
          label(item.brief || item.id, 222, y + 5, sans(23), ink, 460);
        }
        const score = formatPoints(item.points);
        let scoreSize = 25;
        while (scoreSize > 16 && width(ctx, score, serif(scoreSize)) > 148) scoreSize -= 1;
        label(score, 846, y + 4 + (25 - scoreSize) * 0.6, serif(scoreSize), '#007368', 148, 'right');
        ctx.fillStyle = '#deded2';
        ctx.fillRect(54, y + 50, 792, 1);
      });
    }
    heading(tr('社区近期进展', 'Community highlights'), newsY, true);
    let y = newsY + 62;
    news.forEach((item, i) => {
      const h = item.title.length * 35 + item.detail.length * 34 + 35;
      if (i + 1 < news.length) {
        ctx.fillStyle = '#dfca9c';
        ctx.fillRect(146, y + 22, 1, h - 18);
      }
      text(ctx, item.date, 54, y, serif(23), amber);
      text(ctx, '◆', 140, y + 5, sans(14), '#bf903f');
      drawLines(ctx, item.title, 170, y, 35);
      drawLines(ctx, item.detail, 170, y + 6 + item.title.length * 35, 34);
      y += h;
    });
    panel(ctx, 54, overviewY, 792, 72, '#f0ecde', null, 10);
    text(ctx, tr('全站概况', 'Platform'), 78, overviewY + 25, sans(20, 700), amber);
    const {desks, published, accepted} = data.overview;
    [desks, published, accepted].forEach((value, i) => {
      const suffix = tr([' 个研究台', ' 项任务', ' 项已通过'], [' desks', ' tasks', ' passed'])[i];
      const end = [362, 589, 823][i];
      const w = text(ctx, suffix, end, overviewY + 26, sans(19), ink, 'right');
      label(value.toLocaleString('en-US'), end - w - 2, overviewY + 21, serif(24), ink, 122, 'right');
    });
    ctx.fillStyle = '#0b3431';
    ctx.fillRect(0, footerY, W, 238);
    text(ctx, tr('从为百万人的数学，', 'From math for millions'), 54, footerY + 38, serif(34), cream);
    text(ctx, tr('到百万人一起做数学', 'to math by millions'), 54, footerY + 88, serif(38), gold);
    text(ctx, data.invite.url.replace('https://www.', ''), 54, footerY + 171, font(21, MONO, 700), cream);
    data.sites.forEach((site, i) => {
      const cx = 590 + 182 * i;
      panel(ctx, cx - 74, footerY + 30, 148, 148, '#fff', null, 6);
      const side = (site.size + 8) * Math.floor(148 / (site.size + 8));
      drawQr(ctx, site.matrix, site.size, cx, footerY + 104 - Math.floor(side / 2), side);
      text(ctx, site.tag, cx, footerY + 187, sans(19), cream, 'center');
    });
  }

  function toBlob(canvas) {
    return new Promise((resolve, reject) => {
      const out = document.createElement('canvas');
      out.width = W;
      out.height = canvas.height / SCALE;
      const outCtx = out.getContext('2d');
      outCtx.imageSmoothingQuality = 'high';
      outCtx.drawImage(canvas, 0, 0, out.width, out.height);
      out.toBlob(blob => (blob ? resolve(blob) : reject(new Error('export_failed'))), 'image/png');
    });
  }

  // Exposed for the page glue below and for rendering checks.
  window.ShareCard = {render, toBlob};

  // ---- page glue -------------------------------------------------------------
  const STRINGS = {
    zh: {
      loading: '正在生成分享图…',
      ready: '已生成。复制图片发到微信，或在微信里长按图片保存、转发。',
      copied: '已复制图片，去微信粘贴发送。',
      copyFailed: '这个浏览器不支持复制图片，请长按图片保存或下载。',
      share: '分享',
      alt: '我的分享图',
      login: '用知乎登录并关联 GitHub 后，就可以生成自己的分享图。',
      loginLink: '去知乎登录',
      link: '你的知乎账号还没有关联 GitHub，关联后即可生成。',
      linkLink: '去关联 GitHub',
      canonical: '请到 www.goldbach.tech 生成分享图。',
      canonicalLink: '前往 www.goldbach.tech',
      unavailable: '暂时无法生成分享图，请稍后再试。',
    },
    en: {
      loading: 'Generating your share card…',
      ready: 'Ready. Copy the image into WeChat, or long-press it to save and share.',
      copied: 'Image copied. Paste it into WeChat.',
      copyFailed: 'This browser cannot copy images. Long-press the image to save it, or download it.',
      share: 'Share',
      alt: 'My share card',
      login: 'Sign in with Zhihu and link GitHub to generate your own share card.',
      loginLink: 'Sign in with Zhihu',
      link: 'Your Zhihu account is not linked to GitHub yet. Link it to generate the card.',
      linkLink: 'Link GitHub',
      canonical: 'Generate the share card on www.goldbach.tech.',
      canonicalLink: 'Open www.goldbach.tech',
      unavailable: 'The share card is temporarily unavailable. Try again shortly.',
    },
  };

  const lang = (document.documentElement.lang || '').toLowerCase().startsWith('zh') ? 'zh' : 'en';
  const T = STRINGS[lang];
  const button = document.getElementById('share-card-button');
  const dialog = document.getElementById('share-card-dialog');
  if (!button || !dialog || typeof dialog.showModal !== 'function') return;
  const status = document.getElementById('share-card-status');
  const preview = document.getElementById('share-card-preview');
  const actions = document.getElementById('share-card-actions');
  const copyButton = document.getElementById('share-card-copy');
  const downloadLink = document.getElementById('share-card-download');
  const shareButton = document.getElementById('share-card-share');
  let blob = null;
  let downloadUrl = null;

  const element = (tag, className, content) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (content) node.textContent = content;
    return node;
  };

  function dataUrl(blobValue) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = () => reject(new Error('read_failed'));
      reader.readAsDataURL(blobValue);
    });
  }

  function showGate(state, payload) {
    const box = element('div', 'share-card-gate');
    const origin = location.hostname === 'www.goldbach.tech' ? BASE : 'https://www.goldbach.tech/';
    let message = T.unavailable, href = null, label = null;
    if (state === 'login') { message = T.login; href = origin + (payload.next || '').replace(/^\//, ''); label = T.loginLink; }
    else if (state === 'link') { message = T.link; href = origin + (payload.next || '').replace(/^\//, ''); label = T.linkLink; }
    else if (state === 'canonical') { message = T.canonical; href = origin + '?lang=' + lang + '#share-card'; label = T.canonicalLink; }
    box.append(element('p', null, message));
    if (href) {
      const link = element('a', 'button button-primary', label);
      link.href = href;
      box.append(link);
    }
    preview.replaceChildren(box);
    status.textContent = '';
  }

  async function open() {
    if (!dialog.open) dialog.showModal();
    preview.replaceChildren();
    actions.hidden = true;
    status.textContent = T.loading;
    let response, payload = null;
    try {
      response = await fetch(BASE + 'api/share-card?lang=' + lang, {credentials: 'same-origin'});
      payload = await response.json();
    } catch (error) {
      showGate('unavailable', {});
      return;
    }
    if (!response.ok || !payload || payload.state !== 'ready') {
      showGate(payload && payload.state, payload || {});
      return;
    }
    const canvas = document.createElement('canvas');
    const card = payload;
    let image;
    try {
      const originIcon = BASE + 'goldbach-icon.svg';
      const icon = document.querySelector('link[rel="icon"]')?.href || originIcon;
      // Canvas exports need a readable image. Local mirrors may be outside the CDN's CORS policy.
      const logoImage = await loadImage(icon, true).catch(() => loadImage(originIcon));
      try {
        await render(canvas, card, {logoImage});
        blob = await toBlob(canvas);
      } catch (error) {
        // An avatar that cannot be read back taints the canvas; redraw without it.
        await render(canvas, card, {logoImage, allowRemoteAvatar: false});
        blob = await toBlob(canvas);
      }
      image = new Image();
      image.alt = T.alt;
      // A data: URL keeps long-press save working inside the WeChat browser.
      image.src = await dataUrl(blob);
    } catch (error) {
      showGate('unavailable', payload);
      return;
    }
    if (downloadUrl) URL.revokeObjectURL(downloadUrl);
    downloadUrl = URL.createObjectURL(blob);
    downloadLink.href = downloadUrl;
    preview.replaceChildren(image);
    const file = new File([blob], 'goldbach-share.png', {type: 'image/png'});
    shareButton.hidden = !(navigator.canShare && navigator.canShare({files: [file]}));
    actions.hidden = false;
    status.textContent = T.ready;
  }

  button.addEventListener('click', open);
  copyButton.addEventListener('click', async () => {
    if (!blob) return;
    try {
      if (!navigator.clipboard || !window.ClipboardItem) throw new Error('unsupported');
      await navigator.clipboard.write([new ClipboardItem({'image/png': blob})]);
      status.textContent = T.copied;
    } catch (error) {
      status.textContent = T.copyFailed;
    }
  });
  shareButton.addEventListener('click', async () => {
    if (!blob) return;
    try {
      await navigator.share({files: [new File([blob], 'goldbach-share.png', {type: 'image/png'})], title: document.title});
    } catch (error) {
      // The user dismissed the share sheet.
    }
  });
  if (location.hash === '#share-card') open();
})();
