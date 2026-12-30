#!/usr/bin/env python3
"""Zero-dependency non-destructive HTTP functional, cache & latency probe for Goldbach web/frontend."""

from __future__ import annotations

import argparse
import gzip
import json
import sys
import time
import urllib.error
import urllib.request

ENV_BASES = {
    "prod": "https://www.goldbach.tech",
    "staging": "https://staging.goldbach.tech",
}


def fetch(base: str, path: str, *, method: str = "GET", headers: dict[str, str] | None = None,
          data: bytes | None = None, timeout: float = 15.0) -> tuple[int, dict[str, str], bytes, float]:
    hdrs = {"Accept-Encoding": "gzip", "User-Agent": "goldbach-perf-guard/1.1", **(headers or {})}
    req = urllib.request.Request(base.rstrip("/") + path, method=method, headers=hdrs, data=data)
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            ms = (time.monotonic() - t0) * 1000.0
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, raw, ms
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        ms = (time.monotonic() - t0) * 1000.0
        if exc.headers.get("Content-Encoding") == "gzip":
            try:
                raw = gzip.decompress(raw)
            except Exception:
                pass
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, raw, ms


def run_probes(base: str, *, warn_ms: float = 1500.0) -> int:
    failures: list[str] = []
    warnings: list[str] = []

    def check(label: str, ok: bool, detail: str, ms: float) -> None:
        tag = "PASS" if ok else "FAIL"
        slow = " [SLOW]" if ok and ms > warn_ms else ""
        print(f"[{tag}]{slow} {label:46s} {ms:7.1f} ms | {detail}")
        if not ok:
            failures.append(f"{label}: {detail}")
        elif slow:
            warnings.append(f"{label}: {ms:.1f}ms > {warn_ms:.0f}ms")

    print(f"=== Goldbach Endpoint Probe: {base} ===")

    # 1. /health
    st, _, raw, ms = fetch(base, "/health")
    health = json.loads(raw) if st == 200 else {}
    ok = st == 200 and health.get("status") == "ok" and bool(health.get("site_revision"))
    check(
        "GET /health",
        ok,
        f"status={st} rev={str(health.get('site_revision', ''))[:12]} db={health.get('core_database')} writes={health.get('writes_enabled')}",
        ms,
    )

    # 2. Frontend HTML shell & Gate sanity (should stay lightweight SPA shell, not 145 KB legacy SSR)
    for page in ("/", "/problems/legendre/"):
        st, hdrs, raw, ms = fetch(base, page)
        check(
            f"GET {page}",
            st == 200 and 200 < len(raw) < 30000,
            f"status={st} bytes={len(raw)} lang={hdrs.get('content-language', '-')}",
            ms,
        )

    # 3. /api/v1/desks + ETag/304
    st, hdrs, raw, ms = fetch(base, "/api/v1/desks")
    desks = json.loads(raw).get("desks", []) if st == 200 else []
    etag = hdrs.get("etag")
    check("GET /api/v1/desks", st == 200 and len(desks) > 0, f"status={st} desks={len(desks)} etag={bool(etag)}", ms)
    if etag:
        st304, _, _, ms304 = fetch(base, "/api/v1/desks", headers={"If-None-Match": etag})
        check("GET /api/v1/desks (304)", st304 == 304, f"status={st304}", ms304)

    # 4. /api/records?view=summary + ETag/304 + certificate/agent fields
    st, hdrs, raw, ms = fetch(base, "/api/records?view=summary&page=1&limit=12")
    recs = json.loads(raw) if st == 200 else {}
    etag_rec = hdrs.get("etag")
    cc_rec = hdrs.get("cache-control", "")
    results = recs.get("results") or []
    fields_ok = (not results) or ("certificate" in results[0] and "agent" in results[0])
    check(
        "GET /api/records?view=summary",
        st == 200 and bool(etag_rec) and "max-age=" in cc_rec and fields_ok,
        f"status={st} total={recs.get('total')} n={len(results)} cc={cc_rec}",
        ms,
    )
    if etag_rec:
        st304, _, _, ms304 = fetch(base, "/api/records?view=summary&page=1&limit=12", headers={"If-None-Match": etag_rec})
        check("GET /api/records?view=summary (304)", st304 == 304, f"status={st304}", ms304)

    # 5. Batch 5-6 public cached APIs (/api/v1/submissions, /api/v1/projects/liuxiv) + ETag/304
    st, hdrs, raw, ms = fetch(base, "/api/v1/submissions?limit=10")
    subs = json.loads(raw).get("submissions", []) if st == 200 else []
    etag_sub = hdrs.get("etag")
    check(
        "GET /api/v1/submissions?limit=10",
        st == 200 and isinstance(subs, list),
        f"status={st} n={len(subs)} etag={bool(etag_sub)}",
        ms,
    )
    if etag_sub:
        st304, _, _, ms304 = fetch(base, "/api/v1/submissions?limit=10", headers={"If-None-Match": etag_sub})
        check("GET /api/v1/submissions (304)", st304 == 304, f"status={st304}", ms304)

    st, hdrs, raw, ms = fetch(base, "/api/v1/projects/liuxiv?lang=zh&view=board")
    etag_proj = hdrs.get("etag")
    check(
        "GET /api/v1/projects/liuxiv?view=board",
        st == 200 and len(raw) > 100,
        f"status={st} bytes={len(raw)} etag={bool(etag_proj)}",
        ms,
    )
    if etag_proj:
        st304, _, _, ms304 = fetch(base, "/api/v1/projects/liuxiv?lang=zh&view=board", headers={"If-None-Match": etag_proj})
        check("GET /api/v1/projects/liuxiv (304)", st304 == 304, f"status={st304}", ms304)

    # 6. Board read paths (/api/overview, /api/task-page, /api/task, /api/frontend/site)
    st, _, raw, ms = fetch(base, "/api/overview")
    check("GET /api/overview", st == 200 and len(raw) > 100, f"status={st} bytes={len(raw)}", ms)

    st, _, raw, ms = fetch(base, "/api/task-page?state=available&limit=10")
    tp = json.loads(raw) if st == 200 else {}
    gaps = tp.get("gaps") or []
    check("GET /api/task-page", st == 200 and isinstance(gaps, list), f"status={st} gaps={len(gaps)}", ms)

    if gaps:
        tid = gaps[0]["id"]
        st, _, raw, ms = fetch(base, f"/api/task?lemma={tid}")
        check(f"GET /api/task ({tid[:22]})", st == 200 and len(raw) > 50, f"status={st} bytes={len(raw)}", ms)

    st, _, raw, ms = fetch(base, "/api/frontend/site?lang=zh")
    check("GET /api/frontend/site?lang=zh", st == 200 and len(raw) > 100, f"status={st} bytes={len(raw)}", ms)

    # 7. Rankings & My Proofs (paged by 36 matching frontend PAGE_SIZE; cold + warm cache probe)
    st, _, raw, ms = fetch(base, "/api/rankings?mode=all_time&limit=3")
    items = json.loads(raw).get("items", []) if st == 200 else []
    check("GET /api/rankings", st == 200, f"status={st} items={len(items)}", ms)
    handle = items[0]["handle"] if items else "CGandGameEngineLearner"
    mp_path = f"/api/frontend/my-proofs?handle={handle}&lang=zh&limit=36"
    st1, _, raw1, ms1 = fetch(base, mp_path)
    mp = json.loads(raw1) if st1 == 200 else {}
    st2, _, _, ms2 = fetch(base, mp_path)
    mp_items = mp.get("items") or []
    check(
        f"GET /api/frontend/my-proofs ({handle})",
        st1 == 200 and st2 == 200 and mp.get("handle", "").lower() == handle.lower() and len(mp_items) <= 36,
        f"cold={ms1:.0f}ms warm={ms2:.0f}ms items={len(mp_items)} accepted={mp.get('accepted_count')} total={mp.get('total')}",
        ms2,
    )

    # 8. Isolated 404 negative-cache fast path (Batch 7 #589)
    neg_path = "/api/v1/tasks/nonexistent-perf-guard-probe"
    st404_1, _, _, ms404_1 = fetch(base, neg_path)
    st404_2, _, _, ms404_2 = fetch(base, neg_path)
    check(
        "GET /api/v1/tasks/<missing> (404 cache)",
        st404_1 == 404 and st404_2 == 404,
        f"first={st404_1}({ms404_1:.0f}ms) second={st404_2}({ms404_2:.0f}ms)",
        ms404_2,
    )

    # 9. Auth-gated control-plane & desk routes (must cleanly 401/403, never 500/503)
    for method, path, body, expected in (
        ("GET", "/api/v1/tasks?limit=10", None, {401, 403}),
        ("GET", "/api/v1/console/session", None, {401, 403}),
        ("POST", "/api/desk/status", b"{}", {400, 401}),
        ("POST", "/api/desk/display-renew", b"{}", {400, 401}),
        ("POST", "/api/v1/ci-v4/archived", b"{}", {401, 403}),
    ):
        hdrs = {"Content-Type": "application/json"} if body else None
        st, _, _, ms = fetch(base, path, method=method, headers=hdrs, data=body)
        check(f"{method} {path} (auth-gate)", st in expected, f"status={st} expected={sorted(expected)}", ms)

    print("---")
    print(f"Summary: {len(failures)} failed, {len(warnings)} slow warnings (threshold={warn_ms:.0f}ms)")
    if warnings:
        for w in warnings:
            print(f"  WARN: {w}")
    if failures:
        for f in failures:
            print(f"  FAIL: {f}")
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Non-destructive Goldbach frontend & API probe")
    parser.add_argument("--env", choices=("prod", "staging"), default="prod")
    parser.add_argument("--base", default="", help="Custom base URL overriding --env")
    parser.add_argument("--warn-ms", type=float, default=1500.0, help="Warn threshold in ms (includes network RTT)")
    args = parser.parse_args()
    base = args.base or ENV_BASES[args.env]
    return run_probes(base, warn_ms=args.warn_ms)


if __name__ == "__main__":
    sys.exit(main())
