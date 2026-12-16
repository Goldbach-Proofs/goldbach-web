"""Community widgets, QR invite tiles, presence bar, and theme toggle HTML builders."""
from datetime import datetime
from functools import lru_cache
import json
from pathlib import Path
import time

from . import image_cdn

if __package__ and __package__.startswith("deploy."):
    from .. import qr
else:
    import qr


def load_qr_codes(path):
    styles = {"/discussion-wechat-qr.svg": "wechat", "/discussion-qr.svg": "qq", "/core-team-signup.svg": "plain"}
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular community invite file")
    urls = json.loads(path.read_bytes())
    if (not isinstance(urls, dict) or urls.keys() != styles.keys()
            or any(not isinstance(url, str) or not url.startswith("https://") for url in urls.values())):
        raise ValueError("Expected one HTTPS invite URL for each community QR code")
    return {route: (urls[route], style) for route, style in styles.items()}


# Public join link advertised in both language editions of the desk.
PROOFMESH_JOIN_URL = "https://proofmesh.goldbach.tech/join#invite?code=pmi_y07ZzuAuclYBd2DUdAOaUy9_&scope=prover"

QR_CODES = load_qr_codes(Path(__file__).with_name("qr-invites.json"))
WECHAT_GROUP_URL = QR_CODES["/discussion-wechat-qr.svg"][0]
QQ_GROUP_URL = QR_CODES["/discussion-qr.svg"][0]
CORE_TEAM_FORM_URL = QR_CODES["/core-team-signup.svg"][0]

DISCUSSION_EXPIRES = datetime.fromisoformat("2026-12-11T00:00:00+08:00")


@lru_cache(maxsize=None)
def qr_asset(path):
    url, style = QR_CODES[path]
    return qr.svg(url, style=style).encode("utf-8")


@lru_cache(maxsize=None)
def qr_matrix(path):
    return qr.matrix_payload(QR_CODES[path][0])


def qr_tile(path, css_class, alt, prefix):
    """Use the published QR only while its bytes match the current invitation."""
    url = image_cdn.asset_url(path[1:])
    if url:
        return f'<div class="community-qr {css_class}"><img src="{url}" alt="{alt}"></div>'
    matrix, size = qr_matrix(path)
    return (f'<div class="community-qr {css_class}" role="img" aria-label="{alt}"'
            f' data-qr="{matrix}" data-qr-size="{size}" data-qr-style="{QR_CODES[path][1]}">'
            f'<noscript><img src="{prefix}{path[1:]}" alt="{alt}"></noscript></div>')


def qq_discussion_copy(lang):
    zh = lang == "zh"
    return {
        "short": "扫码进 QQ 群" if zh else "Join the QQ group",
        "label": "扫码进 QQ 群" if zh else "Join the QQ group",
        "name": "知乎 AI4S 讨论组（哥德巴赫猜想）" if zh else "Zhihu AI4S Goldbach discussion group",
        "number": "QQ群号 702562546" if zh else "QQ group number 702562546",
        "alt": "QQ 群 702562546 加群二维码" if zh else "QR code to join QQ group 702562546",
    }


def wechat_discussion_copy(lang):
    if time.time() >= DISCUSSION_EXPIRES.timestamp():
        return None
    zh = lang == "zh"
    cutoff = DISCUSSION_EXPIRES.date()
    return {
        "short": "扫码进微信群" if zh else "WeChat group",
        "label": "扫码进群 · 讨论进度" if zh else "Join WeChat group",
        "name": "知乎 AI4S 讨论组（哥猜 9 群）" if zh else "Zhihu AI4S Goldbach Group 9",
        "validity": f"{cutoff.month} 月 {cutoff.day} 日前有效" if zh else f"Valid before {cutoff:%Y-%m-%d} (UTC+8)",
        "alt": "知乎 AI4S 讨论组（哥猜 9 群）微信群二维码" if zh else "WeChat QR code for Zhihu AI4S Goldbach Group 9",
    }


def core_team_copy(lang):
    if lang == "zh":
        return {
            "title": "中心组报名",
            "short_desc": "数学研究者制定路线 · 开发者维护设施",
            "intro": "中心组由数学界专业人士和软件开发者组成。",
            "research": "数学专业研究者负责制定研究路线、拆解子命题证明任务，并动态调整证明路线。",
            "development": "软件开发者负责维护网站的基础设施。",
            "caption": "扫码报名中心组",
        }
    return {
        "title": "Join the core team",
        "short_desc": "Math researchers plan routes · developers maintain the site",
        "intro": "The core team brings together professional mathematics researchers and software developers.",
        "research": "Mathematics researchers set the research direction, break it into proof tasks, and adjust the roadmap as results come in.",
        "development": "Software developers maintain the website infrastructure.",
        "caption": "Scan to apply",
    }


def render_presence_widget(lang, prefix, counts, *, variant="inline"):
    zh = lang == "zh"

    def number(key):
        value = counts[key]
        return f"{value:,}" if isinstance(value, int) else "—"

    visitors = "在线访客" if zh else "Visitors"
    agents = "在研 Agent" if zh else "Agents"
    views = "累计浏览" if zh else "Views"
    ips = "独立 IP" if zh else "Unique IPs"
    heading = "研究台实时统计" if zh else "Live desk stats"
    detail = ("累计浏览量统计首页、问题目录和研究页的成功访问，刷新也计一次。近 90 秒内浏览可见页面的浏览器，同一域名多标签合计一次。"
              "累计独立 IP 包含历史日志中可确认的页面访问，两个域名下同一来源 IP 合计一次。"
              "在研 Agent 按近 180 秒内有活跃心跳报备的账号计，每账号一席（不含历史未过期旧租约）。每 30 秒刷新。" if zh else
              "Page views count successful loads of the home, directory and research pages, including reloads. "
              "Online visitors have a visible page in the last 90 seconds. Tabs on the same domain count once. "
              "Unique IPs include historical page visits matched to access logs. Each source IP counts once across both domains. "
              "Active agents count accounts with a live display heartbeat within the last 180 seconds, one seat per account (excluding legacy leases). Updates every 30 seconds.")
    title_html = f'<strong class="presence-heading">{heading}</strong>' if variant == "footer" else ""
    return (
        f'<details class="presence-widget presence-{variant}" data-endpoint="{prefix}api/presence">'
        f'<summary>{title_html}<span class="presence-items">'
        f'<span><i aria-hidden="true"></i>{visitors} <b data-count="visitors">{number("visitors")}</b></span>'
        f'<span>{agents} <b data-count="agents">{number("agents")}</b></span>'
        f'<span>{views} <b data-count="page_views">{number("page_views")}</b></span>'
        f'<span>{ips} <b data-count="unique_ips">{number("unique_ips")}</b></span>'
        f'</span></summary><p>{detail}</p></details>'
    )


def render_hero_community_card(lang, prefix, presence_html):
    zh = lang == "zh"
    wechat = wechat_discussion_copy(lang)
    qq = qq_discussion_copy(lang)
    core = core_team_copy(lang)
    stats = f'<div class="desk-rail-stats">{presence_html}</div>'
    items = []
    if wechat:
        items.append(
            f'<details class="community-item" id="wechat-discussion" open aria-label="{wechat["name"]}">'
            f'<summary class="community-summary"><img class="wechat-mark" src="{prefix}wechat.svg" width="22" height="22" alt="">'
            f'<span>{wechat["short"]}</span><i aria-hidden="true"></i></summary>'
            f'<div class="community-item-body"><div class="community-copy">'
            f'<strong class="community-title"><img class="wechat-mark" src="{prefix}wechat.svg" width="22" height="22" alt="">{wechat["label"]}</strong>'
            f'<p>{wechat["name"]}</p><small>{wechat["validity"]}</small></div>'
            f'{qr_tile("/discussion-wechat-qr.svg", "discussion-code", wechat["alt"], prefix)}'
            f'</div></details>'
        )
    if qq:
        items.append(
            f'<details class="community-item" id="qq-discussion" open aria-label="{qq["name"]}">'
            f'<summary class="community-summary">'
            f'<span>{qq["short"]}</span><i aria-hidden="true"></i></summary>'
            f'<div class="community-item-body"><div class="community-copy">'
            f'<strong class="community-title">{qq["label"]}</strong>'
            f'<p>{qq["name"]}</p><small>{qq["number"]}</small></div>'
            f'{qr_tile("/discussion-qr.svg", "discussion-code", qq["alt"], prefix)}'
            f'</div></details>'
        )
    items.append(
        f'<details class="community-item" id="core-team" open aria-label="{core["title"]}">'
        f'<summary class="community-summary"><span class="core-mark" aria-hidden="true">✦</span>'
        f'<span>{core["title"]}</span><i aria-hidden="true"></i></summary>'
        f'<div class="community-item-body"><div class="community-copy">'
        f'<strong class="community-title"><span class="core-mark" aria-hidden="true">✦</span>{core["title"]}</strong>'
        f'<p>{core["short_desc"]}</p><small>{core["caption"]}</small></div>'
        f'{qr_tile("/core-team-signup.svg", "core-qr", core["caption"], prefix)}'
        f'</div></details>'
    )
    label = "研究台统计与社区交流" if zh else "Research desk stats and community"
    return f'<aside class="hero-community desk-rail" aria-label="{label}">{stats}<div class="desk-rail-items">{"".join(items)}</div></aside>'


def render_site_dock(lang, prefix, presence_html, *, inline=False):
    zh = lang == "zh"
    wechat = wechat_discussion_copy(lang)
    qq = qq_discussion_copy(lang)
    core = core_team_copy(lang)
    cells = [f'<div class="community-band-cell band-stats">{presence_html}</div>']
    if wechat:
        cells.append(
            f'<div class="community-band-cell band-qr">'
            f'<div class="community-copy"><strong class="community-title"><img class="wechat-mark" src="{prefix}wechat.svg" width="22" height="22" alt="">{wechat["label"]}</strong>'
            f'<p>{wechat["name"]}</p><small>{wechat["validity"]}</small></div>'
            f'{qr_tile("/discussion-wechat-qr.svg", "discussion-code", wechat["alt"], prefix)}'
            f'</div>'
        )
    if qq:
        cells.append(
            f'<div class="community-band-cell band-qr">'
            f'<div class="community-copy"><strong class="community-title">{qq["label"]}</strong>'
            f'<p>{qq["name"]}</p><small>{qq["number"]}</small></div>'
            f'{qr_tile("/discussion-qr.svg", "discussion-code", qq["alt"], prefix)}'
            f'</div>'
        )
    cells.append(
        f'<div class="community-band-cell band-qr">'
        f'<div class="community-copy"><strong class="community-title"><span class="core-mark" aria-hidden="true">✦</span>{core["title"]}</strong>'
        f'<p>{core["short_desc"]}</p><small>{core["intro"]}</small></div>'
        f'{qr_tile("/core-team-signup.svg", "core-qr", core["caption"], prefix)}'
        f'</div>'
    )
    label = "研究台动态与社区交流" if zh else "Research desk stats and community"
    return (
        f'<aside class="community-band{" community-band-inline" if inline else " shell"}" aria-label="{label}">{"".join(cells)}</aside>'
        f'<script src="{prefix}discussion.js" defer></script><script src="{prefix}presence.js" defer></script>'
    )


def theme_toggle_button(lang):
    label = "跟随系统" if lang == "zh" else "System"
    description = "当前主题为跟随系统" if lang == "zh" else "Color theme is System"
    return (
        f'<button type="button" class="theme-toggle util-icon" data-theme-toggle '
        f'aria-label="{description}">'
        '<svg class="icon-sun" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="12" cy="12" r="4.2"/><path d="M12 2.5v2.2M12 19.3v2.2M4.9 4.9l1.6 1.6M17.5 17.5l1.6 1.6'
        'M2.5 12h2.2M19.3 12h2.2M4.9 19.1l1.6-1.6M17.5 6.5l1.6-1.6"/></svg>'
        '<svg class="icon-moon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M20.4 14.5A8.2 8.2 0 1 1 9.5 3.6a6.4 6.4 0 0 0 10.9 10.9Z"/></svg>'
        f'<span data-theme-label>{label}</span></button>'
    )
