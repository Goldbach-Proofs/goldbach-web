from base64 import b64encode
from datetime import datetime, timezone
from functools import lru_cache
from html import escape
import hmac
from io import BytesIO
from pathlib import Path
import subprocess
import sys
from threading import BoundedSemaphore
import unicodedata
from urllib.parse import parse_qs, urlencode
from zipfile import ZIP_DEFLATED, ZipFile

from .metrics import read_body_chunk

if __package__.startswith('deploy.'):
    from ..zhihu_oauth import BASE, ORIGIN
else:
    from zhihu_oauth import BASE, ORIGIN


_STYLE = '''
:root{color-scheme:light;--ink:#18352f;--gold:#77551e;--rule:#b59b67;--paper:#faf5e8;
--serif:Georgia,'Songti SC','Noto Serif CJK SC',SimSun,serif}
*{box-sizing:border-box}body{margin:0;background:#102521;color:var(--ink);font:15px system-ui,sans-serif}
.sheet{position:relative;isolation:isolate;display:flex;flex-direction:column;width:calc(100% - 2rem);max-width:210mm;aspect-ratio:210/297;
  margin:2rem auto 1.2rem;padding:3.4rem 3.6rem 3.1rem;background:var(--paper);
  border:1px solid var(--rule);box-shadow:0 22px 65px #0006;text-align:center}
.sheet::before,.sheet::after{content:'';position:absolute;pointer-events:none;z-index:-1}
.sheet::before{inset:12px;border:1px solid var(--rule);outline:1px solid var(--rule);outline-offset:4px}
.sheet::after{inset:19px 19px auto;height:17rem;background:linear-gradient(180deg,#faf5e8aa,var(--paper)),repeating-radial-gradient(ellipse at 50% -50%,var(--paper) 0 10px,#eadfc5 11px 12px,var(--paper) 13px 18px)}
.kicker,.caption,.registry-label{color:var(--gold);font-size:.72rem;font-weight:700}
.kicker,.caption [lang=en],.registry-label [lang=en]{letter-spacing:.13em;text-transform:uppercase}
.mast{display:flex;justify-content:space-between;gap:1rem;align-items:center;border-bottom:1px solid var(--rule);padding-bottom:.85rem;text-align:left}
.mast strong{display:block;font-family:var(--serif);font-size:1.14rem;letter-spacing:.05em}
.edition{text-align:right}.edition strong{font-size:.93rem}.seal{width:108px;height:auto;aspect-ratio:1;margin:2.3rem auto .85rem;display:block}
h1,.recipient,h2{font-family:var(--serif);line-height:1.14;overflow-wrap:anywhere}
h1{font-size:2.75rem;font-weight:500;margin:.4rem 0 2rem;letter-spacing:.075em}
h1 [lang=en]{display:block;color:var(--gold);font-size:.47em;letter-spacing:.09em;margin-top:.4em}
.recipient{font-size:3.45rem;margin:.45rem 0;color:var(--ink);font-weight:500}
.citation{color:#3d5047;margin:.55rem 0 2.1rem;font-size:.93rem}.citation span{display:block}.citation [lang=en]{font-family:var(--serif);margin-top:.25em}
.task{border-block:1px solid var(--rule);padding:1.45rem 0 1.7rem}
h2{font-size:1.65rem;margin:.45rem 0 .4rem}
h2 [lang=en]{display:block;font-size:.8em;font-weight:400;margin-top:.25em}.task code{font-size:.74rem;overflow-wrap:anywhere}
.notes{display:grid;gap:1.15rem;max-width:30rem;margin:1.35rem auto 0;text-align:left}
.note{padding:0 .85rem;border-inline-start:1px solid var(--rule)}
.notes p{margin:.24rem 0 0;line-height:1.45;overflow-wrap:anywhere;font-size:.91rem}.notes p[lang=en]{font-family:var(--serif);color:#3d5047}
.registry{display:flex;justify-content:space-between;flex-wrap:wrap;gap:.7rem;margin-top:auto;padding-top:1.25rem;text-align:left;font-size:.8rem}
.registry-label{display:block;margin-bottom:.21rem}.registry code{letter-spacing:.045em;overflow-wrap:anywhere}
.actions{display:flex;flex-wrap:wrap;justify-content:center;gap:.6rem;padding:0 1rem 1.5rem}.actions a,.actions span{padding:.55rem .8rem;color:#fff5dd;border:1px solid #aa986a;border-radius:2px}.actions a:hover{background:#244642}
.actions form{flex:0 1 54rem;display:flex;flex-wrap:wrap;gap:.55rem;align-items:center;justify-content:center;color:#fff5dd;padding:.65rem;border:1px solid #aa986a}
.actions input,.actions select,.actions button{font:inherit;max-width:100%;padding:.35rem}.attribution{margin:0;color:var(--gold);font-size:.78rem}
@media screen and (max-width:640px){.sheet{width:calc(100% - 1rem);margin:.5rem auto 1rem;padding:1.6rem 1.45rem}.mast{align-items:start}.mast strong{font-size:.94rem}.kicker{font-size:.62rem}.seal{width:84px;margin-top:1.5rem}h1{font-size:clamp(1.35rem,5.2vw,2.3rem);margin-bottom:1.4rem}.recipient{font-size:clamp(1.8rem,7vw,3rem)}.notes{gap:.85rem}.note{padding:0 .65rem}}
@page{size:A4 portrait;margin:0}
@media print{
  body{background:var(--paper);-webkit-print-color-adjust:exact;print-color-adjust:exact}
  .sheet{width:209.8mm;min-height:296.6mm;aspect-ratio:auto;margin:0 auto;padding:2.7rem 3.4rem;box-shadow:none;border-color:transparent}
  .seal{width:90px;margin:1.6rem auto .65rem}h1{font-size:2.35rem;margin:.3rem 0 1.2rem}
  .recipient{font-size:2.85rem;word-wrap:break-word}.recipient.long-name{font-size:1.85rem}
  .citation{margin:.5rem 0 1.3rem}.task{padding:1rem 0}h2{font-size:1.38rem}
  .notes{gap:.8rem;margin-top:.95rem}.actions{display:none}
}
'''

_PDF_SLOT = BoundedSemaphore(1)
_PDF_TIMEOUT = 10
_PDF_RENDERER = '''
import sys
from weasyprint import CSS, HTML
from weasyprint.urls import URLFetcher

fetcher = URLFetcher(allowed_protocols=('data',))
html = HTML(file_obj=sys.stdin.buffer, url_fetcher=fetcher)
document = html.render()
for size in (14, 12):
    if len(document.pages) == 1:
        break
    compact = CSS(string=f'html {{ font-size: {size}px !important }}', url_fetcher=fetcher)
    document = html.render(stylesheets=[compact])
sys.stdout.buffer.write(document.write_pdf())
'''


@lru_cache(maxsize=1)
def _logo():
    return b64encode(Path(__file__).resolve().parents[1].joinpath('goldbach-icon.png').read_bytes()).decode('ascii')


def render_certificate_pdf(html):
    if not _PDF_SLOT.acquire(blocking=False):
        raise RuntimeError('Certificate PDF renderer is busy')
    try:
        result = subprocess.run([sys.executable, '-I', '-c', _PDF_RENDERER], input=html,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                check=True, timeout=_PDF_TIMEOUT)
        if not result.stdout.startswith(b'%PDF-'):
            raise RuntimeError('Invalid certificate PDF')
        return result.stdout
    finally:
        _PDF_SLOT.release()


def render_certificate(*, handle, task_id, run, attempt, finished_at, gap, lang, page_path, task_path, evidence_url,
                       draft, identity=None, signature='github', real_name='', author_handle='', login=False,
                       offline_pdf=''):
    zh = lang == 'zh'
    languages = {'zh': 'zh-CN', 'en': 'en'}

    def localized(field, language):
        text = gap.get(field + '_' + language)
        if not text and isinstance(gap.get(field), dict):
            text = gap[field].get(language)
        if not text and language == 'zh' and isinstance(gap.get(field), str):
            text = gap[field]
        return text if isinstance(text, str) else ''

    copy = {language: (localized('title', language), draft[f'statement_{language}'], draft[f'value_{language}'])
            for language in languages}

    def bilingual(chinese, english, tag='span', separator=''):
        return separator.join(f'<{tag} lang="{language}">{escape(text)}</{tag}>'
                              for language, text in zip(languages.values(), (chinese, english)) if text)

    task_title = bilingual(copy['zh'][0], copy['en'][0]) or escape(task_id)
    notes = ''.join(f'<div class="note"><div class="caption">{bilingual(*labels, separator=" · ")}</div>'
                    f'{bilingual(copy["zh"][index], copy["en"][index], tag="p")}</div>'
                    for labels, index in ((('命题摘要', 'Statement'), 1), (('研究价值', 'Research value'), 2))
                    if copy['zh'][index] or copy['en'][index])
    certificate_id = f'GB-{run}-{attempt}'
    date = datetime.fromtimestamp(finished_at, timezone.utc).date().isoformat()
    query = urlencode({'run': run, 'attempt': attempt, 'lang': lang})
    pdf_label = '下载证书' if zh else 'Download certificate'
    zip_label = '下载 ZIP' if zh else 'Download ZIP'
    downloads = ''
    if offline_pdf:
        downloads = f'<a href="{escape(offline_pdf)}" download>{pdf_label}</a>'
    elif page_path and not identity:
        href = f'{escape(page_path)}?{escape(query)}&amp;download='
        downloads = f'<a href="{href}pdf">{pdf_label}</a><a href="{href}1">{zip_label}</a>'
    controls = ''
    if identity:
        options = [('github', ('GitHub 用户名' if zh else 'GitHub username') + f' · @{identity["handle"]}')]
        if identity.get('name'):
            options.append(('nickname', ('知乎昵称' if zh else 'Zhihu nickname') + f' · {identity["name"]}'))
        options.append(('real', '自填真名' if zh else 'Enter real name'))
        choices = ''.join(f'<option value="{key}"{" selected" if key == signature else ""}>{escape(label)}</option>'
                          for key, label in options)
        controls = (f'<form method="post" action="{escape(page_path)}?{escape(query)}">'
                    f'<input type="hidden" name="csrf" value="{escape(identity["csrf"])}">'
                    f'<label>{"证书署名" if zh else "Certificate name"} <select name="signature">{choices}</select></label>'
                    f'<label>{"仅选择真名时填写" if zh else "Only for real name"} <input name="real_name" maxlength="64" '
                    f'value="{escape(real_name)}" autocomplete="off"></label>'
                    f'<button name="action" value="preview">{"预览" if zh else "Preview"}</button>'
                    f'<button name="action" value="pdf">{pdf_label}</button>'
                    f'<button name="action" value="download">{zip_label}</button></form>')
    elif login:
        controls = f'<a href="{escape(BASE)}?lang={lang}">{"登录并绑定 GitHub 后可自选署名" if zh else "Sign in and link GitHub to choose a name"}</a>'
    attribution = ''
    if author_handle and (author_handle != handle or signature == 'real'):
        notice = (' · ' + bilingual('姓名由本人填写', 'Name supplied by contributor', separator=' / ')
                  if signature == 'real' else '')
        attribution = f'<p class="attribution">GitHub · @{escape(author_handle)}{notice}</p>'
    evidence = (f'<a href="{escape(evidence_url)}">{"核验记录" if zh else "Verification record"}</a>'
                if evidence_url else '')
    form_policy = "'self'" if identity else "'none'"
    return f'''<!doctype html>
<html lang="{'zh-CN' if zh else 'en'}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action {form_policy}">
<title>形式化证明贡献证书 · Formal Proof Certificate · {escape(handle)}</title><style>{_STYLE}</style></head><body>
<main class="sheet"><header class="mast"><div><strong lang="zh-CN">哥德巴赫开放猜想平台</strong>
<span class="kicker" lang="en">Goldbach Open Conjecture Platform</span></div>
<div class="edition"><strong lang="zh-CN">正式核验通过</strong><span class="kicker" lang="en">Lean verified proof</span></div></header>
<img class="seal" src="data:image/png;base64,{_logo()}" alt="Our Goldbach Proofs" width="108" height="108"><h1>{bilingual('形式化证明贡献证书', 'Formal Proof Certificate')}</h1>
<div class="caption">{bilingual('谨授予', 'Presented to', separator=' · ')}</div><p class="recipient{' long-name' if len(handle) > 24 else ''}">{escape(handle)}</p>{attribution}
<p class="citation">{bilingual('以表彰其完成下列命题的形式化证明，并通过平台正式核验。', 'In recognition of a formally verified proof of the following result.')}</p>
<section class="task"><div class="caption">{bilingual('核验证明', 'Verified Result', separator=' · ')}</div>
<h2>{task_title}</h2><code>{escape(task_id)}</code><div class="notes">{notes}</div></section>
<footer class="registry"><div><span class="registry-label">{bilingual('证书编号', 'Certificate ID', separator=' · ')}</span><code>{escape(certificate_id)}</code></div>
<div><span class="registry-label">{bilingual('核验日期', 'Verified on', separator=' · ')}</span><time datetime="{date}">{date}</time> UTC</div></footer></main>
<nav class="actions" aria-label="{'证书操作' if zh else 'Certificate actions'}">{downloads}{controls}
<a href="{escape(task_path)}">{'查看原题' if zh else 'View task'}</a>{evidence}</nav></body></html>'''.encode()


def serve_certificate(handler, desk, slug, url, record):
    lang = handler.language(url)
    prefix = '' if slug == 'goldbach' else f'/problems/{slug}'
    page_path = prefix + '/certificate'
    query = parse_qs(url.query)
    download = {('1',): 'zip', ('pdf',): 'pdf'}.get(tuple(query.get('download', ())))
    author = record['handle']
    handle = author
    signature = 'github'
    real_name = ''
    oauth = getattr(handler.APP, 'ZHIHU', None)
    identity = oauth.certificate_identity(handler.headers, record['github_uid']) if oauth else None
    if handler.command == 'POST':
        if not identity or handler.headers.get('Origin') != ORIGIN:
            return handler.reply(403, b'{"error":"certificate_owner_required"}')
        try:
            size = int(handler.headers.get('Content-Length', '0'))
            if (handler.headers.get('Transfer-Encoding') or not 0 < size <= 2048
                    or handler.headers.get_content_type() != 'application/x-www-form-urlencoded'):
                raise ValueError
            handler.connection.settimeout(8)
            raw = read_body_chunk(handler, size)
            handler._body_consumed = True
            if len(raw) != size:
                raise ValueError
            fields = parse_qs(raw.decode(), keep_blank_values=True, max_num_fields=4, errors='strict')
            if set(fields) != {'csrf', 'signature', 'real_name', 'action'} or any(len(v) != 1 for v in fields.values()):
                raise ValueError
            csrf, signature, typed_name, action = (fields[k][0] for k in ('csrf', 'signature', 'real_name', 'action'))
            if not hmac.compare_digest(csrf.encode(), identity['csrf'].encode()):
                return handler.reply(403, b'{"error":"invalid_csrf"}')
            if action not in ('preview', 'pdf', 'download'):
                raise ValueError
            download = {'pdf': 'pdf', 'download': 'zip'}.get(action)
            if signature == 'github':
                handle = identity['handle']
            elif signature == 'nickname' and identity.get('name'):
                handle = identity['name']
            elif signature == 'real':
                real_name = unicodedata.normalize('NFC', typed_name.strip())
                if not 1 <= len(real_name) <= 64 or any(unicodedata.category(c)[0] == 'C' for c in real_name):
                    raise ValueError
                handle = real_name
            else:
                raise ValueError
        except (ValueError, OSError):
            message = ('请填写有效署名（真名为 1–64 个字符），然后返回重试。' if lang == 'zh'
                       else 'Choose a valid name (1–64 characters for real names), then go back and retry.')
            return handler.reply(400, message.encode(), 'text/plain', cache='private, no-store')

    status = record['copy_status']
    if status != 'ready':
        if status == 'unconfigured':
            message = ('证书文案生成服务尚未配置，暂不能下载。' if lang == 'zh'
                       else 'Certificate text generation is not configured; download is unavailable.')
        else:
            message = ('正在生成双语证书文案，请稍后刷新。' if lang == 'zh'
                       else 'Generating bilingual certificate text. Refresh this page shortly.')
        return handler.reply(503 if status == 'unconfigured' else 202, message.encode(),
                             'text/plain', cache='private, no-store')

    task_path = f'{prefix}/?' + urlencode({'lemma': record['task_id'], 'lang': lang})
    evidence_url = record['evidence_url']
    if download:
        task_path = ORIGIN + task_path
        if evidence_url.startswith('/'):
            evidence_url = ORIGIN + evidence_url

    name = f'GB-{record["run"]}-{record["attempt"]}'
    # 下载的文件不带登录表单、令牌或任何未使用的姓名。
    body = render_certificate(handle=handle, task_id=record['task_id'], run=record['run'],
                              attempt=record['attempt'], finished_at=record['finished_at'], gap=record['gap'],
                              lang=lang, page_path='' if download else page_path,
                              task_path=task_path, evidence_url=evidence_url, identity=None if download else identity,
                              author_handle=author, signature=signature, real_name=real_name,
                              login=bool(oauth and not identity and not download), draft=record['draft'],
                              offline_pdf=f'{name}.pdf' if download == 'zip' else '')
    if not download:
        return handler.reply(200, body, 'text/html', cache='private, no-store')
    try:
        pdf = render_certificate_pdf(body)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        message = ('暂时无法生成证书文件，请稍后重试。' if lang == 'zh'
                   else 'The certificate file is temporarily unavailable. Please try again later.')
        return handler.reply(503, message.encode(), 'text/plain', cache='private, no-store', retry_after=5)
    if download == 'pdf':
        return handler.reply(200, pdf, 'application/pdf', cache='private, no-store',
                             disposition=f'attachment; filename="{name}.pdf"')
    buffer = BytesIO()
    with ZipFile(buffer, 'w', compression=ZIP_DEFLATED) as archive:
        archive.writestr(f'{name}.html', body)
        archive.writestr(f'{name}.pdf', pdf)
    return handler.reply(200, buffer.getvalue(), 'application/zip', cache='private, no-store',
                         disposition=f'attachment; filename="{name}.zip"')
