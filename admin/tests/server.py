"""Disposable loopback fixture for the console's browser tests.

The parent process reads one JSON line from stdout and closes stdin to exit.
Only temporary credentials and synthetic activity are used.
"""

from contextlib import closing
from hashlib import sha256
from http.server import ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
from random import Random
import secrets
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import webbrowser


ROOT = Path(__file__).resolve().parents[2]
ACCOUNTS = {"super_admin": "operator", "admin": "engineer", "publish": "editor", "submit": "contributor"}


def load_site(root):
    snapshot = root / "current"
    snapshot.mkdir()
    for name in ("gaps.json", "problems.json"):
        shutil.copyfile(ROOT / "tests" / "fixtures" / name, snapshot / name)
    (snapshot / "revision").write_text("a" * 40, encoding="ascii")
    (snapshot / "openings.json").write_text("{}", encoding="ascii")
    (root / "webhook").write_text(secrets.token_hex(32), encoding="ascii")
    # Don't inherit CI endpoints, accounts, DSNs, or CDN configuration from the developer.
    for key in list(os.environ):
        if key.startswith(("GOLDBACH_", "AFDIAN_")):
            del os.environ[key]
    os.environ.update(
        WEB_ENV="local", CREDENTIALS_DIRECTORY=str(root), STATE_DIRECTORY=str(root),
        PUBLIC_ORIGIN="http://127.0.0.1", GOLDBACH_DONATIONS="0",
        GOLDBACH_STATIC_CDN="0", GOLDBACH_IMAGE_CDN="0",
    )
    sys.path.insert(0, str(ROOT / "deploy"))
    spec = importlib.util.spec_from_file_location("console_site", ROOT / "deploy" / "server.py")
    app = importlib.util.module_from_spec(spec)
    app.DATA_SNAPSHOT = snapshot
    spec.loader.exec_module(app)
    app.CONTROL_PLANE.ci_v4_dispatcher.stop()
    return app


def seed(store):
    tokens = {scope: store.issue_token(name, [scope], label="浏览器测试")["token"]
              for scope, name in ACCOUNTS.items()}
    authors = [store.ensure_actor(name) for name in ("algebra", "lin", "euler", "noether")]
    store.create_hard_flag(
        task_id="L-goldbach-prime-weight-extraction", model="gpt-5", harness="codex",
        reason_short="素数对见证提取", evidence="从卷积和为正提取素数对见证时，须单独处理非素数权重为零的情况。",
        flagger={"actor_id": authors[0]["id"], "handle": authors[0]["handle"]},
    )
    now = int(time.time())
    rng = Random(31)
    with store._tx():
        db = store._conn
        db.execute("""
            INSERT INTO routes(desk,id,title_zh,title_en,status,requested_by,created_at)
            VALUES('goldbach','sieve','筛法与素数分布','Sieve methods','pending','editor',?)
        """, (now - 600,))
        db.execute("""
            INSERT INTO actor_hard_flag_permissions(
                identity_key,handle,can_flag,revoke_count,revoked_by_handle,revoked_reason,revoked_at,updated_at)
            VALUES('github:17','test-reporter',0,1,'engineer','重复标记',?,?)
        """, (now - 800, now - 800))
        db.execute("""
            INSERT INTO agent_exchange_entries(
                id,task_id,desk,summary,pr_url,pr_owner,pr_repo,pr_number,
                author_identity,author_actor_id,author_handle,model,harness,source_channel,
                created_at,updated_at)
            VALUES('ex_seed_0001','L-goldbach-prime-weight-extraction','goldbach',
                   '主弧估计思路，欢迎 @euler 在 PR 中对齐引理',
                   'https://github.com/Goldbach-Proofs/goldbach-proofs/pull/123',
                   'Goldbach-Proofs','goldbach-proofs',123,
                   'actor:1',?,'algebra','gpt-5','codex','mcp',?,?)
        """, (authors[0]["id"], now - 500, now - 500))
        db.execute("""
            INSERT INTO agent_exchange_mutes(
                identity_key,handle,muted,reason,muted_by,muted_at,updated_at)
            VALUES('handle:spam-bot','spam-bot',1,'提交非相关 PR 链接','engineer',?,?)
        """, (now - 400, now - 400))
        tasks = []
        for desk, count in (("goldbach", 178), ("twin-primes", 86), ("erdos", 102),
                            ("log-rank", 58), ("legendre", 65), ("odd-perfect", 39)):
            db.execute("""
                INSERT INTO routes(desk,id,title_zh,title_en,created_at)
                VALUES(?,'default','基础引理','Foundations',?)
            """, (desk, now - 86400))
            for n in range(count):
                tid = f"L-{desk}-bound-{n:03d}"
                module = f"Conjectures.{desk.title().replace('-', '')}.Bound{n}"
                status = rng.choices(["open", "proved", "closed", "refuted"], [50, 37, 9, 4])[0]
                statement = f"∀ n : ℕ, n ≤ n + {n}"
                db.execute("""
                    INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,status,metadata_json,
                                      opened_at,created_at,updated_at,author_handle)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,'editor')
                """, (tid, desk, module, "lean/" + module.replace(".", "/") + ".lean", statement,
                      sha256(statement.encode()).hexdigest(), status, json.dumps({"plain_statement": {"zh": f"自然数平移下界 · {n}"}}),
                      now - 31 * 86400, now - 31 * 86400, now - n))
                tasks.append((tid, desk, module))
        for i in range(1, 5):
            db.execute("""
                INSERT INTO workers(worker_id,actor_id,slots_total,slots_busy,cpu_count,mem_free_mb,
                                    capabilities_json,last_seen_at)
                VALUES(?,?,8,?,16,?,'["standard","statement"]',?)
            """, (f"lean-node-0{i}", authors[0]["id"], (3, 4, 1, 0)[i - 1], 8192 * i,
                  now - (i * 15 if i < 4 else 720)))
        # Use a reproducible uneven distribution, including a partial current hour.
        ages = [10, 20, 30, 40, 50]
        for hour in range(24):
            ages.extend(hour * 3600 + rng.randrange(60, 3600) for _ in range(rng.randint(8, 45)))
        for day in range(1, 30):
            ages.extend(day * 86400 + rng.randrange(86400) for _ in range(rng.randint(24, 120)))
        for i, age in enumerate(sorted(ages), 1):
            actor = authors[(i - 1) % len(authors)]
            tid, desk, module = rng.choice(tasks)
            state = {1: "running", 2: "queued", 3: "accepted", 4: "rejected", 5: "error"}.get(i)
            state = state or rng.choices(["accepted", "rejected", "error", "cancelled"], [47, 41, 9, 3])[0]
            created = now - age
            done = state not in ("running", "queued")
            started = None if state == "queued" else created + 2
            elapsed = rng.randrange(520, 24000) if done else 0
            finished = started + elapsed // 1000 if done else None
            sid = f"sub_{i:04d}"
            db.execute("""
                INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,handle,model,harness,
                    bundle_sha256,file_count,total_bytes,files_json,state,points_awarded,elapsed_ms,
                    created_at,started_at,finished_at,diagnostic)
                VALUES(?,?,?,'prove',?,'Proof.lean',?,?,?,'codex',?,1,512,'[]',?,?,?,?,?,?,?)
            """, (sid, desk, tid, module, actor["id"], actor["handle"], rng.choice(["gpt-5", "deepseek-v3"]),
                  sha256(sid.encode()).hexdigest(), state, int(state == "accepted"), elapsed, created, started, finished,
                  "Proof.lean:10:2: unsolved goals" if state == "rejected" else ""))
            job_state = {"accepted": "completed", "rejected": "completed", "error": "failed"}.get(state, state)
            db.execute("""
                INSERT INTO jobs(id,kind,target_id,desk,owner_actor_id,payload_json,state,stage,ci_backend,
                                 worker_id,attempts,created_at,started_at,finished_at)
                VALUES(?,'verify',?,?,?,'{}',?,?,'v4',?,1,?,?,?)
            """, (f"job_{i:04d}", sid, desk, actor["id"], job_state, job_state,
                  "lean-node-01" if started else None, created, started, finished))
        db.execute("UPDATE jobs SET result_json=? WHERE id='job_0005'", (json.dumps({
            "verdict": "error", "error_code": "oom_killed",
            "ci_v4_metrics": {
                "failure_phase": "replaying", "peak_mem_mb": 3456.5, "peak_ram_mb": 3456.5,
                "peak_swap_mb": 0, "observed_sandbox_cpu_usec": 18420000,
                "compile_completion_ratio": 1, "compile_modules_done": 4, "compile_modules_total": 4,
                "compile_bytes_done": 8192, "compile_bytes_total": 8192,
                "compile_backoff_steps": 0, "compile_final_profile": "2j1t",
                "replay_completion_ratio": 0.375, "replay_modules_done": 3, "replay_modules_total": 4,
                "replay_bytes_done": 3072, "replay_bytes_total": 8192,
                "replay_backoff_steps": 1, "replay_final_profile": "1j1t",
            },
        }),))
        db.execute("UPDATE jobs SET result_json=? WHERE id='job_0004'", (json.dumps({
            "verdict": "rejected", "ci_v4_metrics": {
                "compile_completion_ratio": 0, "compile_modules_done": 0, "compile_modules_total": 4,
                "replay_completion_ratio": None, "replay_modules_done": None, "replay_modules_total": 4,
                "peak_ram_mb": 0, "peak_swap_mb": None, "observed_sandbox_cpu_usec": 0,
            },
        }),))
        db.execute("""
            INSERT INTO jobs(id,kind,target_id,desk,payload_json,state,stage,ci_backend,result_json,created_at,finished_at)
            VALUES('job_batch','check_statement','job_batch','goldbach',?,'failed','failed','v4',?,?,?)
        """, (json.dumps({"statements": ["a", "b"]}), json.dumps({
            "verdict": "error", "ci_v4_metrics": {"failure_phase": "checking_statement", "peak_mem_mb": 135.25},
        }), now - 120, now - 110))
        db.execute("""
            INSERT INTO task_ratings(
                id, task_id, desk, rater_type, identity_key, model_key, stars, feedback,
                actor_id, zhihu_uid, github_uid, author_handle, display_name, auth_method,
                source_channel, model, harness, client_name, client_version, created_at, updated_at
            )
            VALUES
                ('rt-seed-human-1', 'L-goldbach-bound-000', 'goldbach', 'human', 'zhihu:10086', '', 5,
                 '题干清晰，拆解粒度很适合形式化入门。', NULL, '10086', 4242, 'euler-fan', '欧拉爱好者',
                 'zhihu_cookie', 'web', '', '', 'Mozilla', '5.0', ?, ?),
                ('rt-seed-ai-1', 'L-goldbach-bound-000', 'goldbach', 'ai', 'github:4242', 'claude-opus-4-6', 4,
                 '边界条件明确，仅依赖基础数论引理。', NULL, '', 4242, 'euler-fan', 'euler-fan',
                 'contributor_pass', 'http_mcp', 'claude-opus-4-6', 'claude-code', 'claude-code', '1.0.0', ?, ?)
        """, (now - 300, now - 300, now - 180, now - 180))
    return tokens


def seed_operations(app):
    """Only this disposable browser fixture has synthetic accounts and traffic."""
    rng = Random(17)
    now = int(time.time())
    names = ("algebra", "lin", "euler", "noether")
    app.ZHIHU.linked_subject = lambda handle: handle.lower() if handle.lower() in names else None
    with closing(sqlite3.connect(app.PAGE_VIEWS_DB)) as db, db:
        for age in range(30):
            day = app._storage.utc_day(now - age * 86400)
            uv = rng.randrange(140, 320)
            pv = uv * 3 + rng.randrange(400)
            db.execute("INSERT INTO page_views_daily VALUES(?,?)", (day, pv))
            db.executemany("INSERT INTO visitor_ips_daily VALUES(?,?)",
                           ((day, str(i).encode()) for i in range(age*30, age*30+uv)))
            accounts = [(day, app._storage.account_day_key(app.IP_KEY, day, name), rng.randint(1, 15))
                        for name in (*names, *(f"sample{i}" for i in range(rng.randrange(12, 36))))]
            db.executemany("INSERT INTO account_views_daily VALUES(?,?,?)", accounts)
            missing = 120 if age == 0 else 0
            db.execute("INSERT INTO account_views_daily VALUES(?,?,?)", (day, b"", pv-sum(r[2] for r in accounts)-missing))
            db.executemany("INSERT INTO client_views_daily VALUES(?,?,?,?,?)",
                           ((day, str(i).encode(), 2 if i%3 else 0, 0 if i%3 else 2, 0) for i in range(uv)))
    with app.DESKS["goldbach"].transaction(write=True) as db:
        db.execute("""INSERT INTO point_adjustments(handle,points,reason,gap,effective_at,created_at)
                      VALUES ('algebra',-320,'fixture','L-goldbach-bound-000',?,?)""", (now-1, now-1))
    # Backdate the origin of the fixture clock before opening the HTTP listener.
    for _ in range(300):
        for _ in range(rng.randrange(6, 40)):
            app.METRICS.record("GET", rng.choice(["/api/tasks", "/api/overview", "/", "/api/v1/tasks"]),
                               rng.choices([200, 429, 503], [99, 0.6, 0.4])[0], rng.randrange(3, 170))
        app.METRICS._started_mono -= 1


def seed_traffic_snapshot(root: Path) -> None:
    now = int(time.time())
    end_hour = (now // 3600) * 3600
    hours = []
    for i in range(48):
        h_ts = end_hour - (47 - i) * 3600
        nginx_b = (320 + (i % 7) * 45) * 1024 * 1024
        is_nic = i >= 24
        ecs_tx = int(nginx_b * 1.12) if is_nic else None
        billable = ecs_tx if ecs_tx is not None else int(nginx_b * 1.08)
        vi_302 = 12 + (i % 5)
        cdn_b = (vi_302 - 1) * 4 * 1024 ** 2
        hours.append({
            "ts": h_ts,
            "nginx_bytes": nginx_b,
            "ecs_tx_bytes": ecs_tx,
            "ecs_rx_bytes": int(nginx_b * 0.15) if is_nic else None,
            "ecs_samples": 60 if is_nic else 0,
            "billable_bytes": billable,
            "billable_source": "ecs_nic" if is_nic else "nginx_estimated",
            "ecs_cost_cny": round((billable / (1024 ** 3)) * 0.80, 4),
            "cdn_est_bytes": cdn_b,
            "cdn_est_cost_cny": round((cdn_b / (1024 ** 3)) * 0.24, 4),
            "cdn_saved_cny": round((cdn_b / (1024 ** 3)) * 0.56, 4),
            "requests": 4200 + i * 15,
            "status": {"2xx": 2800, "3xx": 410, "4xx": 990 + i * 15, "5xx": 1 if i == 45 else 0},
            "codes": {"304": 390, "406": 210, "410": 620, "426": 3, "429": 140},
            "vi_302": vi_302,
            "vi_get_302": vi_302 - 1,
            "vi_unpriced": 0,
            "legacy_task_410": 450,
            "ecs_mode": "public_iptables" if is_nic else None,
            "vi_304": 180,
            "top_endpoint": {"path": "/api/catalogue-status (bare)", "bytes": int(nginx_b * 0.42)},
            "endpoints": [
                {"path": "/api/catalogue-status (bare)", "bytes": int(nginx_b * 0.42), "requests": 45, "s2xx": 28, "s3xx": 0, "s4xx": 17, "s5xx": 0},
                {"path": "/api/v1/tasks", "bytes": int(nginx_b * 0.14), "requests": 220, "s2xx": 180, "s3xx": 15, "s4xx": 25, "s5xx": 0},
            ],
            "clients": [
                {"ip": "203.0.113.42", "ua": "Python-urllib/3.13", "bytes": int(nginx_b * 0.35), "requests": 65, "blocked": 19},
                {"ip": "198.51.100.7", "ua": "goldbach-proofs-cli-v3/2.11.1", "bytes": int(nginx_b * 0.12), "requests": 140, "blocked": 0},
            ],
        })
    snapshot = {
        "schema_version": 1,
        "collected_at": now - 15,
        "host": "goldbach-fixture",
        "iface": "eth0",
        "pricing": {
            "currency": "CNY",
            "ecs_cny_per_gib": 0.80,
            "cdn_cny_per_gib": 0.24,
            "tls_overhead_factor": 1.08,
            "daily_budget_cny": 20.0,
            "reference_balance_cny": 1000.0,
        },
        "verified_imports_gz_bytes": 491520,
        "hours": hours,
    }
    (root / "traffic-billing-hourly.json").write_text(json.dumps(snapshot, separators=(",", ":")), encoding="utf-8")


def main(preview=False):
    with TemporaryDirectory() as directory:
        root = Path(directory)
        seed_traffic_snapshot(root)
        app = load_site(root)
        try:
            tokens = seed(app.CONTROL_PLANE.store)
            seed_operations(app)
            app.METRICS.record("POST", "/api/v1/ci-v4/events", 200, 62500, headers_ms=250, body_ms=500)
            app.METRICS.record("POST", "/api/desk/claim", 200, 1600, headers_ms=450, body_ms=150)
            app.METRICS.record("GET", "/api/tasks", 408, 1250)
            for age, method, path, phase in [
                (125, "POST", "/api/v1/ci-v4/events", "handler"),
                (26, "POST", "/api/v1/ci-v4/events", "body"),
                (1, "GET", "/api/tasks", "response"),
            ]:
                active = app.METRICS.begin_request(time.monotonic() - age)
                active.parsed(method, path)
                active.phase(phase)
            class FixtureHandler(app.Handler):
                # Avoid cluttering the preview terminal with requests.
                def log_message(self, fmt, *args):
                    if not preview:
                        super().log_message(fmt, *args)

            with ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler) as server:
                # Production obtains these counters from the Unix socket gateway.
                server.gateway_stats = lambda: dict(workers=64, max_queued=256, busy=7, pending=0, started=1000,
                                                     uptime_seconds=100, busy_ms=1600000, pending_ms=3900, saturated_ms=2000,
                                                     wait_ms=3900, max_wait_ms=1200, over_1s=1, rejected=2, cancelled=0)
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    url = f"http://127.0.0.1:{server.server_port}"
                    if preview:
                        print("Goldbach 管理控制台 · 仅限本机演示（模拟数据）", url + "/admin/")
                        print("请复制以下任意一个临时令牌登录。请勿在演示站点使用真实令牌。\n")
                        for role, title in (("super_admin", "超级管理员"), ("admin", "管理员"), ("publish", "发布者")):
                            print(title, tokens[role])
                        webbrowser.open(url + "/admin/")
                        input("\n按回车停止预览并清除演示数据…")
                    else:
                        print(json.dumps({"url": url, **tokens}), flush=True)
                        sys.stdin.buffer.read()
                finally:
                    server.shutdown()
                    thread.join()
        finally:
            app.stop_background_threads()


if __name__ == "__main__":
    main(preview=sys.argv[1:] == ["--preview"])
