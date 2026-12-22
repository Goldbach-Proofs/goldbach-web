"""Mirror already-public approved organization logos from production into a staging DB.

Only reads publicly served HTML & PNGs from ``--origin`` (default: https://www.goldbach.tech)
— never touches OAuth sessions or private account rows.
"""
import argparse
from contextlib import closing
import gzip
from html import unescape
import http.client
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlsplit

DEPLOY_DIR = Path(__file__).resolve().parents[2] / "deploy"
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))
import sponsors
import admin_db
from web.three_db_guard import connect_service
from web.image_cdn import ORIGIN as IMAGE_CDN

SECTION_RE = re.compile(
    r'<section class="shell sponsor-wall sponsor-wall-(participant|sponsor)"[^>]*>(.*?)</section>',
    re.S,
)
FIGURE_RE = re.compile(r"<figure>(.*?)</figure>", re.S)
HREF_RE = re.compile(r'<a\s+href="([^"]+)"')
SRC_RE = re.compile(
    r'<img\b[^>]*?\ssrc="(?:(?P<cdn>' + re.escape(IMAGE_CDN) + r')/uploads/sponsors/|(?:[^"<>\s]*/)?sponsors/logo/)'
    r'(?P<ident>[1-9][0-9]{0,15})(?:-(?P<revision>[0-9]{1,16}))?\.png"'
)
CAPTION_RE = re.compile(r"<figcaption>(.*?)</figcaption>", re.S)


def parse_public_wall(html):
    items = []
    for kind, body in SECTION_RE.findall(html):
        for position, fig in enumerate(FIGURE_RE.findall(body), 1):
            src = SRC_RE.search(fig)
            cap = CAPTION_RE.search(fig)
            if not src or not cap:
                continue
            href = HREF_RE.search(fig)
            items.append({
                "id": int(src["ident"]),
                "revision": int(src["revision"] or 0),
                "on_cdn": src["cdn"] is not None and src["revision"] is not None,
                "kind": kind,
                "position": position,
                "name": unescape(cap[1]).strip(),
                "website": unescape(href[1]).strip() if href else "",
            })
    return items


class KeepAliveClient:
    def __init__(self, origin, timeout=15):
        parts = urlsplit(origin.rstrip("/"))
        self.scheme = parts.scheme or "https"
        self.host = parts.hostname
        self.port = parts.port or (443 if self.scheme == "https" else 80)
        self.base_path = parts.path.rstrip("/")
        self.timeout = timeout
        self.conn = None

    def _connect(self):
        self.close()
        cls = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        self.conn = cls(self.host, self.port, timeout=self.timeout)

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except OSError:
                pass
            self.conn = None

    def get(self, path, accept="*/*"):
        headers = {
            "Accept": accept,
            "Accept-Encoding": "gzip",
            "Connection": "keep-alive",
            "User-Agent": "goldbach-staging-logo-sync/1.0",
        }
        target = self.base_path + path
        for attempt in range(3):
            if self.conn is None:
                self._connect()
            try:
                self.conn.request("GET", target, headers=headers)
                resp = self.conn.getresponse()
                raw = resp.read()
                if resp.status == 200:
                    return gzip.decompress(raw) if resp.getheader("Content-Encoding") == "gzip" else raw
                if resp.status in (429, 502, 503, 504) and attempt < 2:
                    self.close()
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise RuntimeError(f"GET {target} failed with HTTP {resp.status}")
            except (http.client.HTTPException, OSError):
                self.close()
                if attempt == 2:
                    raise
                time.sleep(0.5 * (attempt + 1))


def sync_from_origin(origin, db_path):
    return _sync_from_origin(origin, admin_db.legacy_path(db_path), merged=False)


def _sync_from_origin(origin, db_path, *, merged):
    client = KeepAliveClient(origin)
    try:
        html = client.get("/?lang=zh", accept="text/html").decode("utf-8", "replace")
        items = parse_public_wall(html)
        if not items:
            raise RuntimeError(f"No public sponsor logos found at {origin}")
        db_path = Path(db_path)
        if not merged:
            db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(connect_service(db_path, timeout=15)) as db:
            if not merged:
                sponsors.setup(db)
            existing = {
                row[0]: (row[1], row[2])
                for row in db.execute(
                    "SELECT id, revision, length(png) FROM sponsor_logos WHERE owner LIKE 'mirror:%'"
                ).fetchall()
            }
            fetched = {}
            for it in items:
                if (
                    existing.get(it["id"], (None, 0))[0] == it["revision"]
                    and existing.get(it["id"], (None, 0))[1]
                ):
                    continue
                fetched[it["id"]] = client.get(f"/sponsors/logo/{it['id']}-{it['revision']}.png", accept="image/png")

            now = int(time.time())
            keep_ids = {it["id"] for it in items}
            with db:
                db.execute("BEGIN IMMEDIATE")
                sponsors.install_access(db)
                sponsors.logo_publication.setup_mirrored_cdn(db)
                db.execute("DELETE FROM mirrored_cdn_logos")
                db.executemany("INSERT INTO mirrored_cdn_logos(logo_id,revision) VALUES(?,?)",
                               [(item["id"], item["revision"]) for item in items if item["on_cdn"]])
                if keep_ids:
                    placeholders = ",".join("?" for _ in keep_ids)
                    db.execute(
                        f"DELETE FROM sponsor_logos WHERE owner LIKE 'mirror:%' AND id NOT IN ({placeholders})",
                        tuple(keep_ids),
                    )
                for it in items:
                    owner = f"mirror:{it['id']}"
                    if it["id"] in fetched:
                        db.execute(
                            """INSERT INTO sponsor_logos(
                                   id, owner, name, png, state, submitted, reviewer, reviewed,
                                   website, display_position, kind, revision, participant_duplicate
                               ) VALUES (?, ?, ?, ?, 'approved', ?, 'mirror', ?, ?, ?, ?, ?, 0)
                               ON CONFLICT(id) DO UPDATE SET
                                   owner=excluded.owner, name=excluded.name, png=excluded.png,
                                   state='approved', website=excluded.website,
                                   display_position=excluded.display_position, kind=excluded.kind,
                                   revision=excluded.revision, participant_duplicate=0
                               WHERE sponsor_logos.owner LIKE 'mirror:%'""",
                            (
                                it["id"], owner, it["name"], fetched[it["id"]], now, now,
                                it["website"], it["position"], it["kind"], it["revision"],
                            ),
                        )
                    else:
                        db.execute(
                            """UPDATE sponsor_logos
                               SET name=?, website=?, display_position=?, kind=?, revision=?,
                                   state='approved', participant_duplicate=0
                               WHERE id=? AND owner LIKE 'mirror:%'""",
                            (it["name"], it["website"], it["position"], it["kind"], it["revision"], it["id"]),
                        )
                db.execute("""UPDATE sponsor_logos SET access_type=CASE kind WHEN 'participant' THEN 'legacy' ELSE 'internal' END
                              WHERE owner LIKE 'mirror:%'""")
        return len(items), len(fetched)
    finally:
        client.close()


def main():
    parser = argparse.ArgumentParser(description="Sync public approved logos from production into staging DB.")
    parser.add_argument("--origin", default="https://www.goldbach.tech", help="Public production origin")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--db", help="Unbound legacy staging contributor-links.sqlite3 path")
    group.add_argument("--state-dir", type=Path, help="Held staging state directory")
    parser.add_argument("--environment", choices=["staging"])
    args = parser.parse_args()
    if bool(args.state_dir) != bool(args.environment):
        parser.error("三库请同时指定 --state-dir 和 --environment staging")
    if args.state_dir:
        with admin_db.workspace(args.state_dir, "staging", write=True) as root:
            total, downloaded = _sync_from_origin(args.origin, root / "work/goldbach.sqlite3", merged=True)
    else:
        total, downloaded = sync_from_origin(args.origin, args.db)
    print(f"Synced {total} public logos ({downloaded} downloaded, {total - downloaded} cached).")


if __name__ == "__main__":
    main()
