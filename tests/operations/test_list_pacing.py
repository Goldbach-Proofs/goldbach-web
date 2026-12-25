"""Exercise the production list pacing snippets on a private loopback listener."""
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest


NGINX = os.environ.get('NGINX_BIN') or shutil.which('nginx')
CONFIG = Path(__file__).resolve().parents[2] / 'ops/nginx'


@unittest.skipUnless(NGINX, 'Nginx required')
class ListPacing(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / 'logs').mkdir()
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = sock.getsockname()[1]
        # Use a loopback key and a local content handler, never the public site.
        conf = root / 'nginx.conf'
        conf.write_text(r'''
daemon off;
master_process off;
pid nginx.pid;
events {}
http {
    access_log off;
    client_body_temp_path client;
    proxy_temp_path proxy;
    fastcgi_temp_path fastcgi;
    uwsgi_temp_path uwsgi;
    scgi_temp_path scgi;
    map "$request_method:$uri" $gb_rl_v1_tasks {
        default "";
        ~^(?:GET|HEAD):/(?:goldbach/)?api/v1/tasks$ $binary_remote_addr;
    }
    map $arg_summary $gb_rl_v1_tasks_full { default $gb_rl_v1_tasks; 1 ""; }
    map $http_accept_encoding $gb_rl_v1_tasks_raw { default $gb_rl_v1_tasks; gzip ""; }
    map "$uri:$arg_known_manifest" $gb_rl_cat_raw { default ""; /api/catalogue-status: $binary_remote_addr; }
    map $http_accept_encoding $gb_rl_retry_after { default 60; gzip 15; }
    map $http_accept_encoding $gb_rl_429_body { default '{"retry_after":60}'; gzip '{"retry_after":15}'; }
    limit_req_zone $gb_rl_v1_tasks_raw zone=goldbach_v1_tasks_raw:1m rate=1r/m;
    limit_req_zone $binary_remote_addr zone=goldbach_detail:1m rate=1r/s;
    limit_req_zone $binary_remote_addr zone=goldbach_detail_subnet:1m rate=2r/s;
    include "CONFIG/list-pacing-http.inc";
    server {
        listen 127.0.0.1:PORT;
        error_page 429 = @hint;
        location @hint {
            default_type application/json;
            add_header Retry-After $gb_read_wait always;
            return 429 $gb_paced_error;
        }
        location ~ ^/(?:goldbach/)?api/v1/tasks$ {
            if ($arg_hint) { return 429; }
            include "CONFIG/list-pacing.inc";
            limit_req_status 429;
            empty_gif;
        }
        location = /api/task {
            include "CONFIG/detail-pacing.inc";
            limit_req_status 429;
            empty_gif;
        }
        location / { return 429; }
    }
}
'''.replace('CONFIG', str(CONFIG)).replace('PORT', str(self.port)))
        proc = subprocess.Popen([NGINX, '-p', str(root) + '/', '-c', str(conf), '-e', 'stderr'])
        self.addCleanup(proc.wait, timeout=5)
        self.addCleanup(proc.terminate)
        for _ in range(100):
            self.assertIsNone(proc.poll())
            try:
                with socket.create_connection(('127.0.0.1', self.port), timeout=.2):
                    return
            except OSError:
                time.sleep(.02)
        self.fail('test gateway did not start')

    def request(self, path, wait=None, encoding='gzip', method='GET'):
        client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            client.request(method, path, headers={'Accept-Encoding': encoding})
            response = client.getresponse()
            body = response.read()
            self.assertEqual(response.status, 429 if wait else 200)
            if wait:
                self.assertEqual(response.getheader('Retry-After'), str(wait))
                self.assertEqual(json.loads(body)['retry_after'], wait)
        finally:
            client.close()

    def test_bursts_and_retry_after(self):
        for _ in range(6):
            self.request('/api/v1/tasks')
        for _ in range(14):
            self.request('/api/v1/tasks?summary=1')
        self.request('/api/v1/tasks?hint=1', 8)
        self.request('/goldbach/api/v1/tasks?summary=1&hint=1', 2)
        self.request('/api/catalogue-status', 60)
        self.request('/api/catalogue-status?known_manifest=test', 15)
        self.request('/verified-imports.json', 15)

    def test_uncompressed_cap_still_applies(self):
        for _ in range(2):
            self.request('/api/v1/tasks', encoding='identity')
        self.request('/goldbach/api/v1/tasks', 60, encoding='identity')

    def test_short_detail_burst_is_paced(self):
        start = time.monotonic()
        for _ in range(12):
            self.request('/api/task')
        self.assertGreater(time.monotonic() - start, .75)
