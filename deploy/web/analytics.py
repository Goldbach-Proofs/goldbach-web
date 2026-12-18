"""Privacy-bounded web analytics; database work never runs on HTTP threads."""

from concurrent.futures import Future, InvalidStateError
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import os
from queue import Empty, Full, Queue
import re
import stat
from threading import Event, Lock, Thread
import time
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

from .logging_util import emit_event
from .pages import TWIN_PRIMES_SLUG


CLICK_DIMENSIONS = {
    ('zhihu', 'untagged', 'zhihu_other'),
    ('zhihu', 'hero_discussion', 'q2108591052059665116'),
    ('zhihu', 'participate_discussion', 'q2108591052059665116'),
    ('zhihu', 'progress_discussion', 'q2108591052059665116'),
    ('zhihu', 'story_discussion', 'q2111218798225253899'),
    ('zhihu', 'story_discussion', 'q2113745664840679634'),
    ('zhihu', 'news_dialog', 'q2113745664840679634'),
    ('zhihu', 'news_dialog', 'p2115910517739082842'),
    ('zhihu', 'story_discussion', 'p2115910517739082842'),
    ('zhihu', 'hero_origin', 'ai_works'),
    ('zhihu', 'hero_colophon', 'initiator'),
    ('zhihu', 'hero_colophon', 'science'),
    ('zhihu', 'footer_colophon', 'initiator'),
    ('zhihu', 'footer_colophon', 'science'),
    ('zhihu', 'footer_links', 'ai_works'),
    ('zhihu', 'footer_links', 'q2108591052059665116'),
    ('zhihu', 'wall_sponsor', 'science'),
    ('zhihu', 'wall_participant', 'science'),
    ('afdian', 'sponsor_tip', 'donate'),
    ('afdian', 'donations_board', 'donate'),
}
COPY_DIMENSIONS = ('goldbach', 'copy', 'clipboard')
CLIENT_FIELDS = {'client_event_id', 'event_type', 'partner_id', 'placement_id', 'destination_id'}
ZHIHU_CONTENT = {'2108591052059665116', '2111218798225253899', '2113745664840679634', '2115910517739082842'}
LANDINGS = {'/': 'home', '/community/': 'community', '/problems/': 'problems',
            '/versions': 'versions', '/research-changes': 'research_changes',
            f'/problems/{TWIN_PRIMES_SLUG}/': 'problem'}
CAMPAIGNS = {'zhihu', 'wechat', 'github', 'afdian'}
BOT = re.compile(r'bot\b|spider|crawler|slurp|headless|lighthouse|curl/|wget/|python-(?:requests|urllib)|kube-probe', re.I)


@dataclass(frozen=True)
class EventData:
    client_event_id: UUID
    event_type: str
    partner_id: str | None = None
    placement_id: str | None = None
    destination_id: str | None = None
    referrer_domain: str | None = None
    referrer_content_id: str | None = None
    webview: str | None = None
    landing_id: str | None = None
    campaign: str | None = None


def browser_event(body):
    if not isinstance(body, dict) or body.keys() != CLIENT_FIELDS or not all(
        isinstance(value, str) for value in body.values()
    ):
        raise ValueError('invalid fields')
    event_id = UUID(body['client_event_id'])
    if event_id.version != 4 or str(event_id) != body['client_event_id']:
        raise ValueError('invalid event id')
    event_type = body['event_type']
    dims = (body['partner_id'], body['placement_id'], body['destination_id'])
    sponsor = (dims[1] in ('wall_sponsor', 'wall_participant') and dims[2] == 'website'
               and re.fullmatch(r'sponsor_[1-9][0-9]{0,18}', dims[0]))
    if not ((event_type == 'outbound_click' and (dims in CLICK_DIMENSIONS or sponsor))
            or (event_type == 'clipboard_success' and dims == COPY_DIMENSIONS)):
        raise ValueError('invalid event dimensions')
    return EventData(event_id, event_type, *dims)


def is_automated(headers):
    return bool(BOT.search(headers.get('User-Agent', '')[:1024]) or any(
        'prefetch' in headers.get(name, '').lower() for name in ('Purpose', 'Sec-Purpose')
    ))


def page_event(path, headers, problem_slugs=(), public_site=''):
    if is_automated(headers) or len(path) > 4096:
        return None
    try:
        landing = urlsplit(path)
    except ValueError:
        return None
    landing_id = LANDINGS.get(landing.path)
    if not landing_id and landing.path.startswith('/problems/'):
        slug = landing.path.removeprefix('/problems/').removesuffix('/')
        if slug in problem_slugs:
            landing_id = 'problem'
    if not landing_id:
        return None
    campaign = None
    try:
        query = parse_qs(landing.query, max_num_fields=32)
        for key in ('utm_source', 'from'):
            candidate = query.get(key, [''])[0].lower()
            if candidate in CAMPAIGNS:
                campaign = candidate
                break
    except ValueError:
        pass
    domain, content = 'direct', None
    referrer = headers.get('Referer', '')
    if referrer:
        domain = 'other'
        try:
            ref = urlsplit(referrer[:4096])
            host = (ref.hostname or '').rstrip('.') if ref.scheme in ('http', 'https') else ''
            if host and host == urlsplit(public_site).hostname:
                domain = 'internal'
            elif host in ('zhuanlan.zhihu.com', 'github.com'):
                domain = host
            elif host == 'zhihu.com' or host.endswith('.zhihu.com'):
                domain = 'zhihu.com'
            if domain in ('zhihu.com', 'zhuanlan.zhihu.com'):
                match = re.match(r'^/(?:question|p)/([0-9]+)(?:/|$)', ref.path)
                if match and match[1] in ZHIHU_CONTENT:
                    content = match[1]
        except ValueError:
            pass
    ua = headers.get('User-Agent', '')[:1024].lower()
    webview = 'zhihu_app' if 'zhihu' in ua else 'wechat' if 'micromessenger' in ua else 'web'
    return EventData(uuid4(), 'page_view', referrer_domain=domain, referrer_content_id=content,
                     webview=webview, landing_id=landing_id, campaign=campaign)


INSERT = '''INSERT INTO raw.events
    (environment, client_event_id, event_type, received_at, partner_id, placement_id,
     destination_id, referrer_domain, referrer_content_id, webview, landing_id, campaign)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING'''


SLOT_SECONDS = 60
MAX_PENDING_OVERFLOW_SLOTS = 64
PROBE_SECONDS = 1
MAX_PROBE_GAP = 5
CONNECT_DEADLINE_SECONDS = 2
SINK_DEADLINE_SECONDS = 3
CONFIRM = '''INSERT INTO raw.event_coverage_slots (environment, slot_start, generation)
    VALUES (%s, %s, %s) ON CONFLICT DO NOTHING'''


class ActiveSocket:
    def __init__(self, active_path, own_socket_fd):
        self._path = active_path
        self._own = os.fstat(own_socket_fd)
        self._fd = None

    def __call__(self):
        try:
            # Holding the previous symlink open prevents inode reuse after an atomic replacement.
            fd = os.open(self._path, os.O_PATH | os.O_NOFOLLOW)
        except OSError:
            return None
        try:
            link = os.fstat(fd)
            target = os.stat(self._path)
            if (not stat.S_ISLNK(link.st_mode) or not stat.S_ISSOCK(target.st_mode)
                    or not os.path.samestat(self._own, target)
                    or not os.path.samestat(link, os.lstat(self._path))):
                return None
            old_fd, self._fd = self._fd, fd
            fd = old_fd
            return link.st_dev, link.st_ino
        except OSError:
            return None
        finally:
            if fd is not None:
                os.close(fd)

    def close(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


class Analytics:
    def __init__(self, dsn, web_env, capacity=1024, active=None):
        self.environment = {'production': 'prod', 'staging': 'staging'}.get(web_env)
        self.enabled = bool(dsn and self.environment)
        self._dsn = dsn
        self.queue = Queue(maxsize=capacity)
        self._lock = Lock()
        self._clients = {}
        self._recent_events = {}
        self._window = 0
        self._salt = os.urandom(16)
        self._counts = dict(queued=0, committed=0, rate_limited=0, overflow=0, sink_dropped=0)
        self._stop = Event()
        self._wake = Event()
        self._thread = None
        self._conn = None
        self._connector = None
        self._active = active or (lambda: None)
        self._probe_enabled = active is not None
        self._generation = uuid4()
        self._sample = None
        self._next_slot = None
        self._overflow_slots = set()
        self._overflow_range = None
        self._sealed_until = float('-inf')

    def start(self):
        if self.enabled:
            self._thread = Thread(target=self._write, name='analytics-v2', daemon=True)
            self._thread.start()

    def close(self, timeout):
        with self._lock:
            self._stop.set()
            self._wake.set()
        if self._thread:
            self._thread.join(timeout)

    def status(self):
        with self._lock:
            return dict(self._counts, enabled=self.enabled, queued_now=self.queue.qsize())

    def offer(self, event, client):
        if not self.enabled or self._stop.is_set():
            return False
        key = hashlib.blake2s(str(client).encode(), key=self._salt, digest_size=12).digest()
        with self._lock:
            if self._stop.is_set():
                return False
            window = int(time.monotonic()) // 60
            if self._window != window:
                self._window = window
                self._clients.clear()
                self._recent_events.clear()
            if event.client_event_id in self._recent_events:
                return True
            if self._clients.get(key, 0) >= 60 or (key not in self._clients and len(self._clients) >= 4096):
                self._counts['rate_limited'] += 1
                return False
            self._clients[key] = self._clients.get(key, 0) + 1
            received = datetime.fromtimestamp(max(time.time(), self._sealed_until), timezone.utc)
            row = (self.environment, event.client_event_id, event.event_type, received,
                   event.partner_id, event.placement_id, event.destination_id, event.referrer_domain,
                   event.referrer_content_id, event.webview, event.landing_id, event.campaign)
            try:
                self.queue.put_nowait(row)
            except Full:
                self._counts['overflow'] += 1
                if self._probe_enabled:
                    slot = int(received.timestamp() // SLOT_SECONDS) * SLOT_SECONDS
                    if slot not in self._overflow_slots:
                        if len(self._overflow_slots) < MAX_PENDING_OVERFLOW_SLOTS:
                            self._overflow_slots.add(slot)
                        else:
                            first, last = self._overflow_range or (slot, slot)
                            self._overflow_range = min(first, slot), max(last, slot)
                return False
            if len(self._recent_events) >= 8192:
                del self._recent_events[next(iter(self._recent_events))]
            self._recent_events[event.client_event_id] = received
            self._counts['queued'] += 1
            self._wake.set()
        return True

    def _connect(self, connect):
        if self._connector is not None and self._connector.is_alive():
            raise TimeoutError('previous analytics database connection is still pending')
        result = Future()

        def attempt():
            try:
                from psycopg.conninfo import conninfo_to_dict

                hosts = conninfo_to_dict(self._dsn).get('host', '').split(',')
                if any(not host or host.startswith(('/', '@')) or '\\' in host for host in hosts):
                    raise ValueError('analytics database requires explicit TCP hosts')
                conn = connect(
                    self._dsn, connect_timeout=CONNECT_DEADLINE_SECONDS, sslmode='verify-full',
                    gssencmode='disable',
                    application_name='goldbach-analytics-v2', autocommit=True,
                )
            except Exception as error:
                try:
                    result.set_exception(error)
                except InvalidStateError:
                    pass
            else:
                try:
                    result.set_result(conn)
                except InvalidStateError:
                    conn.close()

        self._connector = Thread(target=attempt, name='analytics-connect', daemon=True)
        self._connector.start()
        try:
            return result.result(timeout=CONNECT_DEADLINE_SECONDS)
        except TimeoutError:
            if result.cancel():
                raise TimeoutError('analytics database connection deadline exceeded') from None
            return result.result()

    def _submit(self, rows, slot):
        new_connection = self._conn is None
        if new_connection:
            import psycopg

            class DeadlineConnection(psycopg.Connection):
                def wait(self, gen, interval=0.1, timeout=None):
                    remaining = self.deadline - time.monotonic()
                    if remaining <= 0:
                        self.close()
                        raise TimeoutError('analytics database deadline exceeded')
                    try:
                        return super().wait(gen, interval, remaining if timeout is None else min(timeout, remaining))
                    except psycopg.errors._WaitTimeout:
                        self.close()
                        raise

            self._conn = self._connect(DeadlineConnection.connect)
        self._conn.deadline = time.monotonic() + SINK_DEADLINE_SECONDS
        with self._conn.cursor() as cursor:
            if new_connection:
                cursor.execute('SET statement_timeout = 1500')
            if not rows and slot is None:
                cursor.execute('SELECT 1')
                return 0
            with self._conn.transaction():
                inserted = 0
                if rows:
                    cursor.executemany(INSERT, rows)
                    inserted = cursor.rowcount
                if slot is not None:
                    cursor.execute(CONFIRM, (self.environment, slot, self._generation))
        return inserted

    def _coverage_slot(self):
        if not self._probe_enabled or self._stop.is_set():
            return None, False
        now, tick = time.time(), time.monotonic()
        old = self._sample
        if old is not None and tick - old[1] < PROBE_SECONDS and (
                self._next_slot is None or now < self._next_slot + SLOT_SECONDS):
            return None, False
        active = self._active()
        observed_at = time.time()
        self._sample = now, tick, active
        if (active is None or old is None or old[2] != active or now < old[0]
                or max(now - old[0], tick - old[1], observed_at - now) > MAX_PROBE_GAP
                or abs((now - old[0]) - (tick - old[1])) > PROBE_SECONDS):
            self._next_slot = None
        if self._next_slot is None:
            if active is not None:
                self._next_slot = max((int(observed_at // SLOT_SECONDS) + 1) * SLOT_SECONDS, self._sealed_until)
            return None, True
        start = self._next_slot
        end = start + SLOT_SECONDS
        if now < end or not self.queue.empty():
            return None, True
        # This runs under the offer lock; subsequent events cannot timestamp into a sealed slot.
        self._sealed_until = self._next_slot = end
        overflowed = start in self._overflow_slots
        self._overflow_slots = {slot for slot in self._overflow_slots if slot >= end}
        if self._overflow_range is not None:
            first, last = self._overflow_range
            overflowed = overflowed or first <= start <= last
            if last < end:
                self._overflow_range = None
        if overflowed:
            return None, True
        return datetime.fromtimestamp(start, timezone.utc), True

    def _flush(self, rows):
        with self._lock:
            self._wake.clear()
            for _ in range(64):
                try:
                    rows.append(self.queue.get_nowait())
                except Empty:
                    break
            if not self.queue.empty():
                self._wake.set()
            slot, probe = self._coverage_slot()
        if not (rows or probe):
            return
        try:
            inserted = self._submit(rows, slot)
        except Exception:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            self._sample = self._next_slot = None
            with self._lock:
                self._counts['sink_dropped'] += len(rows)
                for _, event_id, _, received, *_ in rows:
                    if self._recent_events.get(event_id) is received:
                        del self._recent_events[event_id]
            raise
        with self._lock:
            self._counts['committed'] += inserted

    def _write(self):
        try:
            while not self._stop.is_set() or not self.queue.empty():
                self._wake.wait(0.25)
                try:
                    self._flush([])
                except Exception:
                    emit_event('analytics_sink_unavailable', level='WARNING')
                    self._stop.wait(2)
        finally:
            if self._conn is not None:
                self._conn.close()
            if isinstance(self._active, ActiveSocket):
                self._active.close()
