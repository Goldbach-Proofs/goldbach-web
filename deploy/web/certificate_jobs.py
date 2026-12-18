import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from threading import BoundedSemaphore, Event, Lock, Thread
from time import time as _now
from uuid import uuid4


_RETRY_DELAY = 30
_MAX_RETRY_DELAY = 900
_LEASE_SECONDS = 120
_STOP_POLL_SECONDS = 0.05
_RATE_LIMIT_COOLDOWN = 60
_AUTH_COOLDOWN = 300
_TRANSIENT_COOLDOWN = 30
_TRANSIENT_THRESHOLD = 3
_MAX_TRANSIENT_COOLDOWN = 300
_MAX_PROVIDER_COOLDOWN = 1800
_ACTIVE_WORKER = Lock()
_PROVIDER_SLOTS = BoundedSemaphore(2)  # One active request and room for one handover.


def _extract_error(exc):
    reason = getattr(exc, 'reason', None)
    if not isinstance(reason, str) or not reason:
        reason = type(exc).__name__
    status_code = getattr(exc, 'status_code', None)
    if not isinstance(status_code, int) or isinstance(status_code, bool):
        status_code = None
    retry_after = getattr(exc, 'retry_after', None)
    if not isinstance(retry_after, int) or isinstance(retry_after, bool) or retry_after <= 0:
        retry_after = None
    return reason, status_code, retry_after


def _call_provider(generate, statement, context, result, error_box, done):
    try:
        result.append(generate(statement, context))
    except Exception as exc:
        error_box.append(_extract_error(exc))
    finally:
        _PROVIDER_SLOTS.release()
        done.set()


class CertificateJobs:
    """Persistent queue for public statement and context text only."""

    def __init__(self, path, generate, *, on_event=None):
        self._path = Path(path).resolve()
        self._generate = generate
        self._on_event = on_event
        self._state_lock = Lock()
        self._cooldown_until = 0.0
        self._cooldown_streak = 0
        self._transient_streak = 0
        self._last_error = None
        with closing(self._connect()) as db, db:
            try:
                db.execute('PRAGMA journal_mode = WAL')
                db.execute('PRAGMA synchronous = NORMAL')
            except sqlite3.OperationalError:
                pass
            db.execute('''
                CREATE TABLE IF NOT EXISTS certificate_jobs (
                    key TEXT PRIMARY KEY NOT NULL,
                    statement TEXT NOT NULL,
                    context TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    draft TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    available_at REAL NOT NULL,
                    lease_until REAL,
                    claim_token TEXT
                )
            ''')
            db.execute("UPDATE certificate_jobs SET status = 'pending' WHERE status = 'failed'")

    def _connect(self):
        conn = sqlite3.connect(self._path, timeout=5)
        conn.execute('PRAGMA busy_timeout = 5000')
        return conn

    def cooldown_remaining(self) -> float:
        with self._state_lock:
            remaining = self._cooldown_until - _now()
        return remaining if remaining > 0 else 0.0

    def status_summary(self) -> dict:
        with self._state_lock:
            remaining = max(0.0, self._cooldown_until - _now())
            last_error = dict(self._last_error) if self._last_error is not None else None
        return {
            'cooldown_remaining_s': round(remaining, 1),
            'last_error': last_error,
        }

    def _emit(self, event, *, level='INFO', **fields):
        callback = self._on_event
        if callback is None:
            return
        try:
            callback(event, level=level, **fields)
        except Exception:
            pass

    def _record_provider_success(self):
        with self._state_lock:
            self._cooldown_until = 0.0
            self._cooldown_streak = 0
            self._transient_streak = 0
            self._last_error = None

    def _record_provider_failure(self, reason, status_code, retry_after):
        now = _now()
        cooldown = 0
        with self._state_lock:
            if status_code == 429:
                self._cooldown_streak += 1
                self._transient_streak = 0
                base = min(_MAX_PROVIDER_COOLDOWN, _RATE_LIMIT_COOLDOWN * (2 ** min(self._cooldown_streak - 1, 5)))
                cooldown = min(_MAX_PROVIDER_COOLDOWN, max(base, retry_after)) if retry_after else base
                self._cooldown_until = max(self._cooldown_until, now + cooldown)
            elif status_code in (401, 403):
                self._cooldown_streak += 1
                self._transient_streak = 0
                cooldown = min(_MAX_PROVIDER_COOLDOWN, _AUTH_COOLDOWN * (2 ** min(self._cooldown_streak - 1, 3)))
                self._cooldown_until = max(self._cooldown_until, now + cooldown)
            elif (
                reason in ('network_error', 'invalid_response', 'response_too_large')
                or (status_code is not None and status_code >= 500)
            ):
                self._transient_streak += 1
                if self._transient_streak >= _TRANSIENT_THRESHOLD:
                    step = min(self._transient_streak - _TRANSIENT_THRESHOLD, 4)
                    cooldown = min(_MAX_TRANSIENT_COOLDOWN, _TRANSIENT_COOLDOWN * (2 ** step))
                    self._cooldown_until = max(self._cooldown_until, now + cooldown)
            else:
                self._transient_streak = 0
            self._last_error = {
                'reason': reason,
                'status_code': status_code,
                'cooldown_seconds': cooldown,
                'at': int(now),
            }
        return cooldown

    def enqueue(self, key, statement='', context=''):
        """Store only the key in production; inline public text supports standalone tests."""
        if not all(isinstance(value, str) for value in (key, statement, context)):
            raise TypeError('key, statement, and context must be strings')
        with closing(self._connect()) as db, db:
            db.execute('''
                INSERT INTO certificate_jobs (key, statement, context, available_at)
                VALUES (?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET statement = '', context = ''
                WHERE excluded.statement = '' AND excluded.context = ''
                    AND (certificate_jobs.statement != '' OR certificate_jobs.context != '')
            ''', (key, statement, context, _now()))

    def lookup(self, key):
        with closing(self._connect()) as db:
            row = db.execute('SELECT status, draft FROM certificate_jobs WHERE key = ?', (key,)).fetchone()
        if row is None:
            return 'missing', None
        status, draft = row
        return status, json.loads(draft) if status == 'ready' else None

    def _claim(self, token, resolve, stop):
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if stop is not None and stop.is_set():
                return None
            now = _now()
            row = db.execute('''
                SELECT key, statement, context, attempts FROM certificate_jobs
                WHERE ((status = 'pending' AND available_at <= ?)
                    OR (status = 'running' AND lease_until <= ?))
                    AND (? OR statement != '' OR context != '')
                ORDER BY CASE WHEN status = 'running' THEN 0 ELSE 1 END,
                         CASE WHEN status = 'running' THEN lease_until ELSE available_at END,
                         key
                LIMIT 1
            ''', (now, now, resolve is not None)).fetchone()
            if row is not None:
                deadline = now + _LEASE_SECONDS
                db.execute('''
                    UPDATE certificate_jobs SET status = 'running', attempts = attempts + 1,
                        claim_token = ?, lease_until = ? WHERE key = ?
                ''', (token, deadline, row[0]))
                return (*row, deadline)
        return None

    def _finish(self, key, token, status, draft, stop, *, provider_started=False, retry_delay=0):
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            now = _now()
            if stop is not None and stop.is_set() and provider_started:
                # The provider request cannot be recalled. Leave its lease and attempt charged.
                return
            if status == 'release' or (stop is not None and stop.is_set()):
                db.execute('''
                    UPDATE certificate_jobs SET status = 'pending', attempts = attempts - 1,
                        available_at = ?, claim_token = NULL, lease_until = NULL
                    WHERE key = ? AND status = 'running' AND claim_token = ?
                ''', (now, key, token))
            elif status == 'delete':
                db.execute('''
                    DELETE FROM certificate_jobs
                    WHERE key = ? AND status = 'running' AND claim_token = ? AND lease_until > ?
                ''', (key, token, now))
            else:
                db.execute('''
                    UPDATE certificate_jobs SET status = ?, draft = ?, available_at = ?,
                        claim_token = NULL, lease_until = NULL
                    WHERE key = ? AND status = 'running' AND claim_token = ? AND lease_until > ?
                ''', (status, draft, now + (retry_delay if status == 'pending' else 0), key, token, now))

    def run_once(self, *, resolve=None, stop=None) -> bool:
        """Return whether a job was claimed; resolve its public inputs before and after generation."""
        if self.cooldown_remaining() > 0:
            return False
        if stop is None:
            return self._run_once(resolve, stop)
        if stop.is_set() or not _ACTIVE_WORKER.acquire(blocking=False):
            return False
        try:
            if self.cooldown_remaining() > 0:
                return False
            if not _PROVIDER_SLOTS.acquire(blocking=False):
                return False
            return self._run_once(resolve, stop)
        finally:
            _ACTIVE_WORKER.release()

    def _run_once(self, resolve, stop):
        provider_started = False
        error_box = []
        try:
            token = uuid4().hex
            row = self._claim(token, resolve, stop)
            if row is None:
                return False
            key, statement, context, prior_attempts, deadline = row
            if stop is not None and stop.is_set():
                self._finish(key, token, 'release', None, stop)
                return True
            retry_delay = min(_MAX_RETRY_DELAY, _RETRY_DELAY * 2 ** min(prior_attempts, 5))
            try:
                public = (statement, context) if resolve is None else resolve(key)
            except Exception:
                self._finish(key, token, 'pending', None, stop, retry_delay=retry_delay)
                return True
            if public is None:
                self._finish(key, token, 'delete', None, stop)
                return True
            if stop is not None and stop.is_set():
                self._finish(key, token, 'release', None, stop)
                return True
            if _now() >= deadline:
                return True
            result = []
            if stop is None:
                try:
                    result.append(self._generate(*public))
                except Exception as exc:
                    error_box.append(_extract_error(exc))
            else:
                done = Event()
                worker = Thread(target=_call_provider, args=(self._generate, *public, result, error_box, done),
                                name='certificate-provider', daemon=True)
                try:
                    worker.start()
                except RuntimeError:
                    self._finish(key, token, 'release', None, stop)
                    raise
                provider_started = True
                while not stop.is_set() and _now() < deadline:
                    if done.wait(_STOP_POLL_SECONDS):
                        break
                if stop.is_set() or not done.is_set() or _now() >= deadline:
                    return True
        finally:
            if stop is not None and not provider_started:
                _PROVIDER_SLOTS.release()

        status, draft = 'pending', None
        try:
            if result:
                draft = json.dumps(result[0], ensure_ascii=False, allow_nan=False)
                status = 'ready'
        except Exception:
            pass
        if status == 'ready':
            self._record_provider_success()
        elif error_box:
            reason, status_code, retry_after = error_box[0]
            cooldown = self._record_provider_failure(reason, status_code, retry_after)
            self._emit(
                'certificate_copy_failed',
                level='WARNING',
                reason=reason,
                status_code=status_code,
                cooldown_seconds=cooldown,
                attempts=prior_attempts + 1,
            )
            if cooldown > 0:
                detail = f'{reason} status={status_code}' if status_code is not None else reason
                print(f'Certificate copy paused for {cooldown}s ({detail})', file=sys.stderr, flush=True)
        if resolve is not None:
            try:
                current = resolve(key)
            except Exception:
                status, draft = 'pending', None
            else:
                if current is None:
                    status, draft = 'delete', None
                elif current != public:
                    status, draft = 'release', None
        self._finish(key, token, status, draft, stop,
                     provider_started=provider_started, retry_delay=retry_delay)
        return True
