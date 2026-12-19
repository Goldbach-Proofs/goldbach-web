"""Local phase-1 approval, control directory and runtime subprocess."""
import hashlib
import json
import os
import subprocess
import sys
from contextlib import closing, contextmanager
from http.client import HTTPConnection

from tests import ROOT
from tests.support.snapshots import SnapshotFixture

SHA = 'e' * 40


class ApprovalFixture(SnapshotFixture):
    def setUp(self):
        super().setUp()
        self.edit('platform', "UPDATE desks SET visibility='reserve' WHERE slug != 'goldbach'")
        self.edit('task-display', """INSERT INTO display_heartbeat_credits(
            desk,lease_id,hour_index,github_uid,handle,gap,points,credited_at)
            VALUES('goldbach',123,1,1,'fixture','fixture',1,1700000000)""")
        self.migrate()
        self.control = self.parent / "control"
        self.control.mkdir()
        self.catalogue = self.graph.parent
        for name, data in [('gaps.json','{"gaps": [], "tracks": []}'),('problems.json','{}'),
                           ('history.json','[]'),('revision','d'*40)]:
            (self.catalogue/name).write_text(data)
        from deploy.web.dep_overlay import empty_overlay
        for name, content in [('openings.json', '{}'), ('verified-imports.json', '{}'),
                              ('proof-base-revision', hashlib.sha256(b'{}').hexdigest()[:16]),
                              ('dependency-overlay.json', json.dumps(empty_overlay('d' * 40)))]:
            (self.catalogue / name).write_text(content)
        self.marker = self.control / ('phase1-production-'+SHA) / 'approved.json'

    def command(self, action, *extra, ok=True):
        result = subprocess.run([sys.executable, '-B', str(ROOT/'ops/phase1_gate.py'), action,
            '--state-dir', str(self.control), '--environment', 'production', '--site-sha', SHA, *extra],
            capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode == 0, ok, result.stderr[-1300:])

    @contextmanager
    def running(self, sha=SHA):
        env = dict(os.environ, WEB_ENV='production', SITE_SHA=sha, GOLDBACH_RATE_LIMIT='enforce', GOLDBACH_STATIC_CDN='0',
                   GOLDBACH_IMAGE_CDN='0', PUBLIC_ORIGIN='http://127.0.0.1',
                   DATA_ROOT=str(self.parent/'no-current'), RELEASE_ROOT=str(self.parent),
                   CREDENTIALS_DIRECTORY=str(self.parent), STATE_DIRECTORY=str(self.control))
        with subprocess.Popen([sys.executable,'-B',str(ROOT/'ops/runtime.py')], env=env,
                              stdout=subprocess.PIPE, text=True) as proc:
            try:
                port = int(proc.stdout.readline())
                def get(url='/health', method='GET', expected=200, body=None):
                    with closing(HTTPConnection('127.0.0.1',port,timeout=10)) as conn:
                        conn.request(method, url, body=body, headers={'Host':'127.0.0.1'})
                        resp = conn.getresponse()
                        self.assertEqual(resp.status,expected)
                        data = resp.read()
                        return json.loads(data) if url=='/health' else data
                yield get
            finally:
                proc.terminate()
                proc.wait(timeout=10)
