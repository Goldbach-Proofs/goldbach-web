from tests import DEPLOY, ROOT, enable_deploy_imports
import io
import json
import unittest
from email.message import Message
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from pathlib import Path
import sys

enable_deploy_imports()
from web.analytics import Analytics, browser_event, page_event
from web.handler_post import PostRoutesMixin


class AnalyticsTest(unittest.TestCase):
    def click(self):
        return dict(client_event_id=str(uuid4()), event_type='outbound_click', partner_id='zhihu',
                    placement_id='untagged', destination_id='zhihu_other')

    def test_only_known_browser_dimensions_are_accepted(self):
        click = self.click()
        self.assertEqual(browser_event(click).partner_id, 'zhihu')
        for invalid in (dict(click, user_agent='private'), dict(click, destination_id='random-id'),
                        dict(click, event_type='page_view'), dict(click, partner_id=[]),
                        dict(click, client_event_id='not-a-uuid')):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                browser_event(invalid)

    def test_homepage_tags_are_accepted_by_ingestion(self):
        class Tags(HTMLParser):
            def __init__(self):
                super().__init__()
                self.events = []

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                fields = ('partner_id', 'placement_id', 'destination_id')
                keys = ('data-partner-id', 'data-placement-id', 'data-destination-id')
                if tag == 'a' and any(key in attrs for key in keys):
                    self.events.append({field: attrs[key] for field, key in zip(fields, keys)})

        for filename in ('zh.html', 'en.html'):
            parser = Tags()
            parser.feed((DEPLOY / filename).read_text(encoding='utf-8'))
            self.assertGreaterEqual(len(parser.events), 6)
            for dimensions in parser.events:
                with self.subTest(filename=filename, dimensions=dimensions):
                    self.assertEqual(browser_event(dict(self.click(), **dimensions)).partner_id, 'zhihu')

    def test_sponsor_credits_distinguish_hero_and_footer(self):
        import sponsors

        for render, placement in ((sponsors.author_colophon, 'hero_colophon'),
                                  (sponsors.footer_credit, 'footer_colophon')):
            html = render(None, 'zh', '')
            self.assertEqual(html.count(f'data-placement-id="{placement}"'), 1)
            self.assertNotIn('data-destination-id="initiator"', html)
            # Existing historical events are still valid.
            for destination in ('science', 'initiator'):
                event = browser_event(dict(self.click(), placement_id=placement, destination_id=destination))
                self.assertEqual(event.destination_id, destination)

    def test_page_event_retains_only_known_dimensions(self):
        event = page_event('/?utm_source=zhihu&email=private', {
            'Referer': 'https://www.zhihu.com/question/2108591052059665116?token=private',
            'User-Agent': 'Mozilla/5.0 ZhihuHybrid private',
        })
        self.assertEqual((event.landing_id, event.referrer_domain, event.referrer_content_id,
                          event.webview, event.campaign),
                         ('home', 'zhihu.com', '2108591052059665116', 'zhihu_app', 'zhihu'))
        self.assertNotIn('private', repr(event))
        self.assertEqual(page_event('/', {'Referer': 'https://zhihu.com.example.com/private'}).referrer_domain, 'other')
        self.assertIsNone(page_event('/', {'User-Agent': 'Googlebot'}))
        self.assertIsNone(page_event('/private-user-path', {}))

    def test_official_twin_primes_page_is_counted_without_a_catalogue_entry(self):
        event = page_event('/problems/twin-primes/?lang=en', {}, problem_slugs=('goldbach',))
        self.assertIsNotNone(event)
        self.assertEqual((event.event_type, event.landing_id), ('page_view', 'problem'))

    def test_twin_primes_analytics_excludes_redirects_robots_and_unknown_paths(self):
        for path, headers in (
            ('/problems/twin-primes', {}),
            ('/problems/twin-primes/', {'User-Agent': 'Googlebot'}),
            ('/problems/twin-primes/', {'Sec-Purpose': 'prefetch'}),
            ('/problems/twin-primes/unknown/', {}),
            ('/problems/twin-primes-other/', {}),
        ):
            with self.subTest(path=path, headers=headers):
                self.assertIsNone(page_event(path, headers))

    def test_disabled_and_overloaded_collection_do_not_wait_for_database(self):
        event = browser_event(self.click())
        self.assertFalse(Analytics('', 'production').offer(event, 'ip'))
        self.assertFalse(Analytics('dsn', 'local').offer(event, 'ip'))
        collector = Analytics('dsn', 'staging', capacity=2)
        self.assertTrue(collector.offer(browser_event(self.click()), 'ip'))
        self.assertTrue(collector.offer(browser_event(self.click()), 'ip'))
        self.assertFalse(collector.offer(browser_event(self.click()), 'ip'))
        row = collector.queue.get_nowait()
        self.assertEqual(row[0], 'staging')
        self.assertNotIn('ip', row)

    def test_rate_limit_is_per_client(self):
        collector = Analytics('dsn', 'production')
        for _ in range(60):
            self.assertTrue(collector.offer(browser_event(self.click()), 'first'))
        self.assertFalse(collector.offer(browser_event(self.click()), 'first'))
        self.assertTrue(collector.offer(browser_event(self.click()), 'second'))

    def test_duplicate_events_do_not_consume_queue_space_or_event_quota(self):
        from unittest.mock import patch

        collector = Analytics('dsn', 'production')
        event = browser_event(self.click())
        with patch('web.analytics.time.monotonic', return_value=120):
            self.assertTrue(collector.offer(event, 'ip'))
            for _ in range(60):
                collector.offer(event, 'ip')
            self.assertTrue(collector.offer(browser_event(self.click()), 'ip'))
        self.assertEqual(collector.queue.qsize(), 2)
        self.assertEqual(collector.status()['rate_limited'], 0)

    def test_postgres_connection_requires_explicit_tcp_hosts(self):
        try:
            import psycopg  # noqa: F401 - verify the optional driver loads
        except ImportError:
            self.skipTest('requires psycopg')
        for dsn in ('dbname=test', 'host=/tmp dbname=test', 'host=@postgres dbname=test',
                    "host='db.example.test,/tmp' dbname=test", "host='db.example.test,' dbname=test"):
            with self.subTest(dsn=dsn):
                connect = Mock()
                with self.assertRaises(ValueError):
                    Analytics(dsn, 'staging')._connect(connect)
                connect.assert_not_called()

    def test_postgres_tcp_connection_forces_tls_not_gss(self):
        try:
            import psycopg  # noqa: F401 - verify the optional driver loads
        except ImportError:
            self.skipTest('requires psycopg')
        connect = Mock()
        Analytics('host=db.example.test sslmode=disable gssencmode=prefer', 'staging')._connect(connect)
        self.assertEqual(connect.call_args.kwargs['sslmode'], 'verify-full')
        self.assertEqual(connect.call_args.kwargs['gssencmode'], 'disable')

    def test_daily_report_labels_limit_as_filter_and_points_to_drop_counter(self):
        root = ROOT / 'ops' / 'analytics' / 'grafana' / 'dashboards'
        for environment in ('prod', 'staging'):
            with self.subTest(environment=environment):
                panels = json.loads((root / environment / 'traffic.json').read_text(encoding='utf-8'))['panels']
                self.assertIn('通过限流', panels[0]['description'])
                self.assertIn('/api/metrics', panels[3]['description'])
                self.assertIn('analytics_v2.rate_limited', panels[3]['description'])
                self.assertIn('不是日报日合计', panels[3]['description'])

    def test_rate_limit_is_counted_separately_without_a_coverage_hole(self):
        collector = Analytics('dsn', 'staging', active=lambda: True)
        _, run, at, stamps = self.coverage_clock(collector)
        run(75)
        for _ in range(60):
            self.assertTrue(collector.offer(browser_event(self.click()), 'first'))
        self.assertFalse(collector.offer(browser_event(self.click()), 'first'))
        run(120)
        self.assertEqual(stamps(), [at(60)])
        self.assertEqual(collector.status()['rate_limited'], 1)
        self.assertEqual(collector.status()['overflow'], 0)
        self.assertEqual(collector.status()['sink_dropped'], 0)

    def test_database_peer_accepts_tcp_but_never_answers_probe_or_write(self):
        import socket
        import struct
        import threading
        from unittest.mock import patch

        try:
            import psycopg
        except ImportError:
            self.skipTest('requires psycopg')

        def read(stream, size):
            data = stream.read(size)
            if len(data) != size:
                raise EOFError
            return data

        def packet(kind, body):
            return kind + struct.pack('!I', len(body) + 4) + body

        def receive(stream):
            kind = read(stream, 1)
            size, = struct.unpack('!I', read(stream, 4))
            return kind, read(stream, size - 4)

        for write in (False, True):
            with self.subTest(write=write), socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                listener.listen()
                listener.settimeout(6)
                swallowed = threading.Event()
                reported = threading.Event()
                server_errors = []

                def peer():
                    try:
                        with listener.accept()[0] as conn, conn.makefile('rb') as stream:
                            conn.settimeout(8)
                            size, = struct.unpack('!I', read(stream, 4))
                            read(stream, size - 4)
                            conn.sendall(packet(b'R', b'\0' * 4)
                                         + packet(b'S', b'server_version\x0018.0\x00')
                                         + packet(b'S', b'client_encoding\x00UTF8\x00')
                                         + packet(b'S', b'standard_conforming_strings\x00on\x00')
                                         + packet(b'Z', b'I'))
                            in_transaction = False
                            while True:
                                kind, body = receive(stream)
                                if (write and kind == b'P' and b'INSERT INTO raw.events' in body
                                        or not write and kind == b'Q' and body == b'SELECT 1\0'):
                                    swallowed.set()
                                    while conn.recv(4096):
                                        pass
                                    return
                                if kind == b'X':
                                    return
                                if kind != b'Q' or not body.startswith((b'BEGIN', b'COMMIT', b'SET ')):
                                    raise AssertionError((kind, body))
                                command = body.split(b' ', 1)[0].rstrip(b'\0')
                                if command in (b'BEGIN', b'COMMIT'):
                                    in_transaction = command == b'BEGIN'
                                conn.sendall(packet(b'C', command + b'\0')
                                             + packet(b'Z', b'T' if in_transaction else b'I'))
                    except (OSError, EOFError, AssertionError) as error:
                        if not swallowed.is_set():
                            server_errors.append(error)

                # Keep the real libpq wire/timeout behavior; only the local test peer omits TLS.
                get_params = psycopg.Connection._get_connection_params.__func__

                def cleartext(cls, dsn, **kwargs):
                    return get_params(cls, dsn, **dict(kwargs, sslmode='disable'))

                server = threading.Thread(target=peer, daemon=True)
                server.start()
                dsn = f'host=127.0.0.1 port={listener.getsockname()[1]} user=test gssencmode=disable'
                collector = Analytics(dsn, 'staging', active=lambda: True)
                if write:
                    self.assertTrue(collector.offer(browser_event(self.click()), 'first'))
                def report(*args, **kwargs):
                    if threading.current_thread() is collector._thread:
                        reported.set()

                with patch.object(psycopg.Connection, '_get_connection_params', classmethod(cleartext)), \
                        patch('web.analytics.emit_event', side_effect=report):
                    collector.start()
                    try:
                        self.assertTrue(swallowed.wait(2), server_errors)
                        self.assertTrue(reported.wait(4), 'database worker stayed blocked after TCP ACK')
                        self.assertEqual(collector.status()['sink_dropped'], int(write))
                        self.assertEqual(collector.status()['committed'], 0)
                        self.assertIsNone(collector._next_slot)
                        self.assertIsNone(collector._conn)
                    finally:
                        collector.close(1)
                server.join(1)
                self.assertFalse(server.is_alive())

    def test_stalled_dns_times_out_without_overlapping_attempts_and_can_recover(self):
        import socket
        import threading
        from unittest.mock import MagicMock, patch

        try:
            import psycopg
        except ImportError:
            self.skipTest('requires psycopg')

        entered, release, reported = (threading.Event() for _ in range(3))
        late = Mock()
        resolve_count = []
        options = []
        collector = Analytics('host=analytics.example.test gssencmode=disable', 'staging')
        event = browser_event(self.click())

        def resolve(*args, **kwargs):
            resolve_count.append(1)
            if len(resolve_count) == 1:
                entered.set()
                if not release.wait(8):
                    raise AssertionError('test did not release DNS')
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 5432))]

        def connect_attempt(cls, conninfo, **kwargs):
            options.append(psycopg.conninfo.conninfo_to_dict(conninfo))
            if len(options) == 1:
                return late
            connection = MagicMock()
            connection.cursor.return_value.__enter__.return_value.rowcount = 1
            return connection

        with patch('socket.getaddrinfo', side_effect=resolve), \
                patch.object(psycopg.Connection, '_connect_attempt', classmethod(connect_attempt)), \
                patch('web.analytics.emit_event', side_effect=lambda *a, **kw: reported.set()):
            collector.start()
            try:
                self.assertTrue(collector.offer(event, 'first'))
                self.assertTrue(entered.wait(2))
                self.assertTrue(reported.wait(3), 'writer waited for blocked DNS')
                self.assertEqual(collector.status()['sink_dropped'], 1)
                reported.clear()
                self.assertTrue(collector.offer(event, 'second'))
                self.assertTrue(reported.wait(3), 'failed batch kept the event in the dedupe cache')
                self.assertEqual(collector.status()['sink_dropped'], 2)
                self.assertEqual(len(resolve_count), 1)
                closed = threading.Event()
                late.close.side_effect = closed.set
                release.set()
                self.assertTrue(closed.wait(2), 'late connection was not closed')
                self.assertTrue(collector.offer(browser_event(self.click()), 'third'))
            finally:
                release.set()
                collector.close(3)
        self.assertEqual(collector.status()['committed'], 1)
        self.assertEqual(len(resolve_count), 2)
        self.assertTrue(all((p['host'], p['hostaddr'], p['sslmode']) ==
                            ('analytics.example.test', '127.0.0.1', 'verify-full') for p in options))

    def test_database_failure_discards_batch_and_keeps_worker_alive(self):
        import threading
        from unittest.mock import patch

        collector = Analytics('dsn', 'production')
        reported = threading.Event()
        class Connection:
            connect = Mock(side_effect=OSError('private connection detail'))

        driver = SimpleNamespace(Connection=Connection)
        with patch.dict(sys.modules, psycopg=driver), patch('web.analytics.emit_event', side_effect=lambda *a, **kw: reported.set()) as log:
            collector.start()
            try:
                self.assertTrue(collector.offer(browser_event(self.click()), 'ip'))
                self.assertTrue(reported.wait(2))
                self.assertTrue(collector._thread.is_alive())
                self.assertEqual(collector.status()['sink_dropped'], 1)
                self.assertNotIn('private', str(log.call_args))
            finally:
                collector.close(2)

    def coverage_clock(self, collector):
        from datetime import datetime, timezone
        from unittest.mock import patch

        self.tick = 0
        self.wall_offset = 0
        epoch = 1800000000
        sink = Mock(return_value=0)
        for target, kwargs in (
                ('web.analytics.time.time', dict(side_effect=lambda: epoch + self.tick + self.wall_offset)),
                ('web.analytics.time.monotonic', dict(side_effect=lambda: self.tick)),
        ):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        collector._submit = sink

        def run_through(last_tick):
            while self.tick < last_tick:
                self.tick += 1
                collector._flush([])

        def at(second):
            return datetime.fromtimestamp(epoch + second, timezone.utc)

        def stamps():
            return [call.args[1] for call in sink.call_args_list if call.args[1] is not None]

        return sink, run_through, at, stamps

    def test_empty_slots_require_healthy_sink_and_do_not_backfill(self):
        collector = Analytics('dsn', 'staging', active=lambda: True)
        sink, run, at, stamps = self.coverage_clock(collector)
        run(89)
        sink.side_effect = OSError('offline')
        with self.assertRaises(OSError):
            run(90)
        sink.side_effect = None
        run(180)
        self.assertEqual(stamps(), [at(120)])

    def test_boundary_batch_and_seal_are_ordered_with_event_offers(self):
        collector = Analytics('dsn', 'staging', active=lambda: True)
        sink, run, at, stamps = self.coverage_clock(collector)
        run(119)
        self.assertTrue(collector.offer(browser_event(self.click()), 'a'))

        def offer_after_seal(rows, slot):
            self.assertEqual(slot, at(60))
            self.assertEqual([row[3] for row in rows], [at(119)])
            self.tick = 119  # Even a wall clock step cannot put a later offer in the sealed slot.
            self.assertTrue(collector.offer(browser_event(self.click()), 'b'))
            return len(rows)

        sink.side_effect = offer_after_seal
        self.tick = 120
        collector._flush([])
        self.assertEqual(collector.queue.get_nowait()[3], at(120))
        self.assertEqual(stamps(), [at(60)])

    def test_overflow_at_minute_boundary_only_invalidates_new_minute(self):
        collector = Analytics('dsn', 'staging', capacity=1, active=lambda: True)
        _, run, at, stamps = self.coverage_clock(collector)
        run(119)
        self.tick = 120
        self.assertTrue(collector.offer(browser_event(self.click()), 'a'))
        self.assertFalse(collector.offer(browser_event(self.click()), 'a'))
        collector._flush([])
        run(240)
        self.assertEqual(stamps(), [at(60), at(180)])

    def test_multiple_pending_overflows_survive_a_clock_excursion(self):
        collector = Analytics('dsn', 'staging', capacity=1, active=lambda: True)
        _, run, at, stamps = self.coverage_clock(collector)
        run(119)
        self.tick = 120
        self.assertTrue(collector.offer(browser_event(self.click()), 'a'))
        self.assertFalse(collector.offer(browser_event(self.click()), 'a'))
        self.wall_offset = 120
        self.assertFalse(collector.offer(browser_event(self.click()), 'a'))
        self.wall_offset = 0
        collector._flush([])
        run(360)
        self.assertEqual(stamps(), [at(60), at(180), at(300)])

    def test_overflow_tracking_at_capacity_preserves_holes_and_recovers(self):
        from unittest.mock import patch

        collector = Analytics('dsn', 'staging', capacity=1, active=lambda: True)
        _, run, at, stamps = self.coverage_clock(collector)
        run(119)
        self.tick = 120
        with patch('web.analytics.MAX_PENDING_OVERFLOW_SLOTS', 2, create=True):
            self.assertTrue(collector.offer(browser_event(self.click()), 'a'))
            for self.wall_offset in (0, 120, 240, 360):
                self.assertFalse(collector.offer(browser_event(self.click()), 'a'))
        self.wall_offset = 0
        collector._flush([])
        run(600)
        self.assertEqual(stamps(), [at(60), at(180), at(300), at(540)])

    def test_clock_rollback_cannot_reopen_a_sealed_overflow_minute(self):
        collector = Analytics('dsn', 'staging', capacity=1, active=lambda: True)
        _, run, at, stamps = self.coverage_clock(collector)
        run(119)
        self.assertTrue(collector.offer(browser_event(self.click()), 'a'))
        self.assertFalse(collector.offer(browser_event(self.click()), 'a'))
        run(120)
        self.wall_offset = -120
        run(300)
        self.assertEqual(stamps(), [at(120)])

    def test_overflow_and_failed_event_batch_leave_holes(self):
        collector = Analytics('dsn', 'staging', capacity=1, active=lambda: True)
        sink, run, at, stamps = self.coverage_clock(collector)
        run(75)
        self.assertTrue(collector.offer(browser_event(self.click()), 'a'))
        self.assertFalse(collector.offer(browser_event(self.click()), 'a'))
        run(130)
        self.assertTrue(collector.offer(browser_event(self.click()), 'a'))
        sink.side_effect = OSError('failed batch')
        with self.assertRaises(OSError):
            run(131)
        sink.side_effect = None
        run(240)
        self.assertEqual(collector.status()['sink_dropped'], 1)
        self.assertEqual(stamps(), [at(180)])

    def test_rolling_activity_follows_real_socket_identity_and_never_backfills(self):
        import os
        import socket
        import tempfile
        from contextlib import ExitStack
        from web.analytics import ActiveSocket

        if not hasattr(os, 'O_PATH'):
            self.skipTest('requires Linux O_PATH and Unix socket identity')
        with tempfile.TemporaryDirectory() as directory, ExitStack() as resources:
            root = Path(directory)
            active = root / 'active.sock'

            def slot(color):
                path = root / color / 'site.sock'
                path.parent.mkdir(exist_ok=True)
                listener = resources.enter_context(socket.socket(socket.AF_UNIX))
                candidate = path.with_suffix('.new')
                listener.bind(str(candidate))
                listener.listen()
                candidate.replace(path)
                fd = os.open(path, os.O_PATH)
                resources.callback(os.close, fd)
                source = ActiveSocket(active, fd)
                resources.callback(source.close)
                return source, listener

            def select(color):
                candidate = root / '.next'
                candidate.symlink_to(f'{color}/site.sock')
                candidate.replace(active)

            blue, _ = slot('blue')
            green, old_green_listener = slot('green')
            select('blue')
            collector = Analytics('dsn', 'staging', active=blue)
            _, run, at, stamps = self.coverage_clock(collector)
            self.assertIsNotNone(blue())
            self.assertIsNone(green())
            run(118)
            select('green')
            select('blue')  # Both promotions occur between samples.
            run(181)
            self.assertEqual(stamps(), [at(120)])
            select('green')
            self.assertIsNone(blue())
            self.assertIsNotNone(green())
            run(240)
            self.assertEqual(stamps(), [at(120)])
            replacement, _ = slot('green')
            old_green_listener.close()
            self.assertIsNone(green())
            self.assertIsNotNone(replacement())

    def test_route_checks_origin_and_accepts_valid_json(self):
        class Handler(PostRoutesMixin):
            path = '/api/analytics/v2'
            connection = Mock()
            APP = SimpleNamespace(PUBLIC_SITE='https://example.test/', ANALYTICS=Mock(enabled=True))

            def client_ip(self):
                return '192.0.2.1'

            def reply(self, status, body):
                return status, body

        handler = Handler()
        data = json.dumps(self.click()).encode()
        handler.rfile = io.BytesIO(data)
        handler.headers = Message()
        handler.headers['Content-Length'] = str(len(data))
        handler.headers['Content-Type'] = 'application/json'
        handler.headers['Origin'] = 'https://unrelated.test'
        self.assertEqual(handler.do_POST()[0], 403)
        self.assertEqual(handler.rfile.tell(), 0)
        handler.headers.replace_header('Origin', 'https://example.test')
        self.assertEqual(handler.do_POST(), (204, b''))
        self.assertEqual(handler.APP.ANALYTICS.offer.call_args.args[0].event_type, 'outbound_click')
        self.assertTrue(handler._body_consumed)
