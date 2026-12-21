"""Publish content-addressed copies of the public Goldbach board, never the draft catalogue."""
import base64
from dataclasses import dataclass
import gzip
import hashlib
import json
import logging
import os
from threading import Thread
import time

from . import board, oss_cdn

LOG = logging.getLogger(__name__)
POLL_SECONDS = 5
MIN_PUBLISH_SECONDS = 15
MAX_DELTA_ROWS = 48
MAX_DELTA_RAW = 256 * 1024
MAX_DELTA_GZIP = 32 * 1024


def _text(value, language, fallback):
    if isinstance(value, dict):
        value = value.get(language) or value.get("zh") or value.get("en")
    return value if isinstance(value, str) and value else fallback


def _project(desk, data):
    # Compare all rendered fields (including dependency and translation edits).
    # The regular catalogue hash covers only statements and generated flags.
    gaps = data["gaps"]
    if not 0 < len(gaps) <= 100_000 or len(gaps) != data["counts"]["published"]:
        return None
    bits = bytearray((len(gaps) + 7) // 8)
    rows = []
    seen = set()
    accepted = 0
    for index, gap in enumerate(gaps):
        gid = gap["id"]
        route = board.map_route(desk, desk, gap)
        program, role = gap.get("program") or "unclassified", gap.get("role") or "lemma"
        parents = gap.get("depends_on") or []
        parent = gap.get("route_parent")
        if (not all(isinstance(s, str) and s for s in (gid, route, program, role)) or gid in seen
                or not isinstance(parents, (list, tuple)) or not all(isinstance(p, str) and p for p in parents)):
            return None
        seen.add(gid)
        origin = parent if isinstance(parent, str) and parent and parent != gid else None
        text = gap.get("plain_statement")
        rows.append((gid, route, program, role, tuple(parents), origin,
                     _text(text, "zh", gid), _text(text, "en", gid)))
        if gap["proved"]:
            bits[index // 8] |= 1 << (index % 8)
            accepted += 1
    if accepted != data["counts"]["accepted"]:
        return None
    return rows, base64.b64encode(bits).decode("ascii")


def _node(row):
    gid, route, program, role, parents, origin, _, _ = row
    node = dict(id=gid, route=route, program=program, role=role, parents=parents)
    if origin:
        node["originId"] = origin
    return node


def _objects(rows):
    core = [_node(row) for row in rows]
    for part, payload in (("core", core), ("zh", [r[6] for r in rows]), ("en", [r[7] for r in rows])):
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        if len(raw) > 64 * 1024 * 1024:
            raise ValueError("Atlas payload too large")
        body = gzip.compress(raw, compresslevel=5, mtime=0)
        if len(body) > 8 * 1024 * 1024:
            raise ValueError("Compressed atlas too large")
        yield part, hashlib.sha256(body).hexdigest(), body


@dataclass(frozen=True, eq=False)
class _Delta:
    # Retain only CDN hashes and insertion positions, never another full bundle.
    base: dict
    positions: frozenset[int]
    digest: str
    body: bytes


@dataclass(frozen=True, eq=False)
class _Bundle:
    rows: list
    hashes: dict
    files: dict
    delta: _Delta | None


def _insertions(previous, ready, rows):
    """Build one patch against the last verified CDN files, even across upload retries."""
    if previous is None or (previous is not ready and previous.delta is None):
        return None
    pending = previous.delta if previous is not ready else None
    base = pending.base if pending else previous.hashes
    prior = pending.positions if pending else frozenset()
    growth = len(rows) - len(previous.rows)
    if growth <= 0 or growth + len(prior) > MAX_DELTA_ROWS:
        return None

    # Both projections have unique IDs. Every previous row, including both
    # translations and all dependencies, must survive unchanged and in order.
    inserts = []
    remaining = MAX_DELTA_RAW
    old = 0
    for index, row in enumerate(rows):
        if old < len(previous.rows) and row == previous.rows[old]:
            old += 1
            if old - 1 not in prior:
                continue
        elif index - old >= growth:
            return None
        # Bound temporary allocations even if a single statement is enormous.
        remaining -= sum(len(value) for value in row if isinstance(value, str)) + sum(map(len, row[4]))
        if remaining < 0:
            return None
        inserts.append(dict(_node(row), index=index, zh=row[6], en=row[7]))
    if old != len(previous.rows):
        return None
    raw = json.dumps(inserts, ensure_ascii=False, separators=(",", ":")).encode()
    if len(raw) > MAX_DELTA_RAW:
        return None
    body = gzip.compress(raw, compresslevel=5, mtime=0)
    if len(body) > MAX_DELTA_GZIP:
        return None
    return _Delta(base, frozenset(row["index"] for row in inserts), hashlib.sha256(body).hexdigest(), body)


class Publisher:
    """Keep one local bundle. A slow OSS transfer cannot stall local snapshot preparation."""

    def __init__(self, app, stop, environment, *, upload_enabled=True):
        self.app, self.stop = app, stop
        self.upload_enabled = upload_enabled
        self.environment = environment
        self.origin = oss_cdn.ATLAS_ORIGINS[environment]
        self.local = self.ready = None
        self.verified = {}
        self.published_generation = None
        self.next_refresh = self.next_publish = self.next_upload = 0.0
        self.retry = 15
        self.uploader = None
        self.thread = Thread(target=self.run, name="goldbach-atlas", daemon=True)

    def _current(self, bundle, *, data=None):
        # Never warm a board, read a database or contact OSS from an asset GET.
        # Hard invalidation removes the entry. A soft refresh may replace only
        # assignments/proofs, so validate the ordered public fields once per snapshot.
        if self.stop.is_set() or bundle is not self.local:
            return None
        cache, desk = self.app.BOARD_CACHE, self.app.DESK
        entry = cache.snapshots.get(desk)
        if not entry or time.monotonic() - entry[0] > board.SNAPSHOT_STALE_MAX:
            return None
        _, snapshot, meta = entry
        if data is not None and snapshot is not data:
            return None
        if meta.get("atlas_bundle") is not bundle:
            projected = board._snapshot_view(meta, "atlas_projection", _project, desk, snapshot)
            if projected is None or projected[0] != bundle.rows:
                return None
            meta["atlas_bundle"] = bundle
        if (self.app.BOARD_CACHE is not cache or cache.snapshots.get(desk) is not entry
                or self.local is not bundle):
            return None
        return meta["atlas_projection"][1]

    def descriptor(self, desk, data):
        bundle = self.local
        if bundle is None or desk is not self.app.DESK:
            return None
        proofs = self._current(bundle, data=data)
        if proofs is None:
            return None
        ready = self.ready is bundle
        if not ready and bundle.delta is not None:
            delta = bundle.delta
            return "atlas_delta", dict(delta.base, v=1, environment=self.environment,
                                       base_count=len(bundle.rows) - len(delta.positions),
                                       count=len(bundle.rows), proofs=proofs, delta=delta.digest)
        name = "atlas" if ready else "atlas_origin"
        return name, dict(bundle.hashes, v=1, environment=self.environment, count=len(bundle.rows),
                          proofs=proofs, origin=True)

    def file(self, digest, *, delta=False):
        bundle = self.local
        if bundle is None:
            return None
        if delta:
            patch = bundle.delta
            # Readers may still be downloading the base when the new CDN
            # snapshot goes live. Their patch is valid until its rows change.
            if patch is None or digest != patch.digest or self._current(bundle) is None:
                return None
            return patch.body
        if digest not in bundle.files or self._current(bundle) is None:
            return None
        return bundle.files[digest]

    def _prepare(self):
        cache, desk = self.app.BOARD_CACHE, self.app.DESK
        now = time.monotonic()
        entry = cache.snapshots.get(desk)
        generation = (id(cache), cache.gen.get(desk, 0))
        if not entry or entry[0] <= now:
            if generation != self.published_generation and now >= self.next_refresh:
                self.next_refresh = now + board.SNAPSHOT_TTL
                board.trigger_background_refresh(self.app, desk)
            return
        _, data, meta = entry
        if self.local is not None and self._current(self.local, data=data) is not None:
            self.published_generation = generation
            return
        if now < self.next_publish:
            return
        self.next_publish = now + MIN_PUBLISH_SECONDS
        projected = board._snapshot_view(meta, "atlas_projection", _project, desk, data)
        if projected is None:
            LOG.warning("Atlas has inconsistent or empty public data, omitting the descriptor")
            return
        rows, _ = projected
        hashes, files = {}, {}
        for name, digest, body in _objects(rows):
            hashes[name] = digest
            files[digest] = body
        delta = _insertions(self.local, self.ready, rows)
        latest = cache.snapshots.get(desk)
        if (self.stop.is_set() or not latest or self.app.BOARD_CACHE is not cache or
                self.app.DESK is not desk or time.monotonic() - latest[0] > board.SNAPSHOT_STALE_MAX):
            return
        if latest[1] is not data:
            view = board._snapshot_view(latest[2], "atlas_projection", _project, desk, latest[1])
            if view is None or view[0] != rows:
                return
        # Publish all layers together. Keep no history of withdrawn versions.
        self.ready = None
        self.local = _Bundle(rows, hashes, files, delta)
        self.published_generation = generation

    def _upload(self, bundle):
        for digest, body in bundle.files.items():
            if self._current(bundle) is None:
                return
            if digest not in self.verified:
                key = oss_cdn.atlas_key(self.environment, digest)
                oss_cdn.publish_atlas(key, body, self.origin)
                self.verified[digest] = None
                if len(self.verified) > 12:
                    self.verified.pop(next(iter(self.verified)))
        if self._current(bundle) is not None:
            self.ready = bundle
            LOG.info("Goldbach atlas published: %s rows, core %s", len(bundle.rows), bundle.hashes["core"][:12])

    def _try_upload(self, bundle):
        try:
            self._upload(bundle)
        except Exception as exc:
            LOG.warning("Atlas upload failed (%s), retry in %ds", type(exc).__name__, self.retry)
            self.next_upload = time.monotonic() + self.retry
            self.retry = min(self.retry * 2, 300)
        else:
            self.retry = 15

    def sync(self, *, background=False):
        self._prepare()
        bundle = self.local
        if (not self.upload_enabled or bundle is None or self.ready is bundle or time.monotonic() < self.next_upload
                or (self.uploader and self.uploader.is_alive()) or self._current(bundle) is None):
            return
        if background:
            self.next_upload = time.monotonic() + MIN_PUBLISH_SECONDS
            self.uploader = Thread(target=self._try_upload, args=(bundle,), name="goldbach-atlas-oss", daemon=True)
            self.uploader.start()
        else:
            self._upload(bundle)

    def run(self):
        while not self.stop.is_set():
            try:
                self.sync(background=True)
            except Exception as exc:
                LOG.warning("Atlas preparation failed (%s)", type(exc).__name__)
            self.stop.wait(POLL_SECONDS)


def start(app, stop):
    environment = os.getenv("WEB_ENV")
    cdn = os.getenv("GOLDBACH_ATLAS_CDN") == "1"
    if not cdn and os.getenv("GOLDBACH_ATLAS_ORIGIN") != "1":
        return None
    if environment not in oss_cdn.ATLAS_ORIGINS:
        return None
    if os.getenv("PUBLIC_ORIGIN", "").rstrip("/") != oss_cdn.ATLAS_ORIGINS[environment]:
        LOG.warning("Atlas disabled: unexpected public origin")
        return None
    publisher = Publisher(app, stop, environment, upload_enabled=cdn)
    publisher.thread.start()
    return publisher
