"""POST route dispatcher mixin: tracking, desk actions, and signed verdict ingestion."""

from contextlib import closing
import hashlib
import hmac
import json
import re
import sqlite3
from .three_db_guard import connect_service
import time
from urllib.parse import urlsplit

if __package__ and __package__.startswith("deploy."):
    from .. import donations, reductions
    from ..zhihu_oauth import BASE as ZHIHU_PATH
else:
    import donations
    import reductions
    from zhihu_oauth import BASE as ZHIHU_PATH

from .desk.protocol import submission_files_digest, verify_contributor_pass, verify_upload_ticket
from .desk.schema import ensure_verdicts_table
from .logging_util import emit_event
from .metrics import read_body_chunk
from .analytics import browser_event, is_automated


def _read_exact_body(handler, size):
    """Read a size-checked payload once, marking EOF as consumed even on a short read."""
    raw = read_body_chunk(handler, size) if size else b""
    handler._body_consumed = True
    if len(raw) != size:
        raise ValueError("incomplete")
    return raw


class PostRoutesMixin:
    def analytics_post(self):
        collector = self.APP.ANALYTICS
        if not collector.enabled:
            return self.reply(404, b'{}')
        if (self.headers.get('Origin') != self.APP.PUBLIC_SITE.rstrip('/')
                or self.headers.get('Sec-Fetch-Site', 'same-origin') != 'same-origin'):
            return self.reply(403, b'{}')
        if (self.headers.get('Content-Type', '').partition(';')[0].strip().lower() != 'application/json'
                or self.headers.get('Transfer-Encoding')):
            return self.reply(415, b'{}')
        sizes = self.headers.get_all('Content-Length', [])
        if len(sizes) != 1 or not re.fullmatch(r'[0-9]{1,4}', sizes[0]):
            return self.reply(400, b'{}')
        size = int(sizes[0])
        if not 1 <= size <= 1024:
            return self.reply(413, b'{}')
        try:
            self.connection.settimeout(2)
            raw = read_body_chunk(self, size)
            if len(raw) != size:
                return self.reply(400, b'{}')
            self._body_consumed = True
            event = browser_event(json.loads(raw.decode('utf-8')))
        except (ValueError, OSError, RecursionError):
            return self.reply(400, b'{}')
        if not is_automated(self.headers):
            collector.offer(event, self.client_ip())
        return self.reply(204, b'')

    def track_post(self):
        app = self.APP
        rate_limiter = getattr(app, "RATE_LIMITER", None)
        if rate_limiter is not None and not rate_limiter.check_origin(self.headers):
            if rate_limiter.should_emit_event("origin_rejected", self.client_ip(), bucket="public_track"):
                emit_event("origin_rejected", level="WARN", path="/api/track")
            return self.reply(403, b'{"error":"forbidden_origin"}')
        try:
            self.connection.settimeout(10)
            size = int(self.headers.get("Content-Length", "0"))
            if size < 0:
                raise ValueError()
            if size > app.TRACK_BODY_LIMIT:
                remaining = min(size, 262144)
                while remaining > 0:
                    chunk = read_body_chunk(self, min(remaining, 65536))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                return self.reply(413, b'{"error":"payload too large"}')
            body = json.loads(_read_exact_body(self, size))
            if not isinstance(body, dict) or not isinstance(body.get("key"), str) or body["key"] not in app.TRACK_KEYS:
                raise ValueError()
            target = body.get("target")
            if target is not None and (not isinstance(target, str) or len(target) > 400 or not app.TRACK_TARGET.fullmatch(target)):
                raise ValueError()
            app.record_link_click(body["key"], target)
            if body["key"] == "js-error":
                if rate_limiter is None or rate_limiter.allow_js_error_warn(self.client_ip()):
                    emit_event("frontend_js_error", level="WARN")
        except (ValueError, TypeError, KeyError, OSError, RecursionError):
            return self.reply(400, b'{"error":"invalid request body"}')
        except sqlite3.Error as error:
            app.METRICS.record_sqlite_error()
            emit_event("sqlite_error", level="ERROR", detail=f"link_click: {error}")
            self.log_error("Link click counter unavailable")
            return self.reply(503, b'{"error":"clicks unavailable"}')
        return self.reply(200, b'{"ok":true}')

    def desk_post(self, desk, path, slug):
        app = self.APP
        rate_limiter = getattr(app, "RATE_LIMITER", None)
        if rate_limiter is not None and path in ("/api/desk/claim", "/api/desk/prepare-task"):
            auth_header = self.headers.get("X-Goldbach-Auth")
            has_verified_auth = bool(auth_header and verify_contributor_pass(app.SECRET, auth_header, int(time.time())))
            has_fleet = bool(path == "/api/desk/claim" and self.headers.get("X-Goldbach-Fleet"))
            if not has_verified_auth and not has_fleet:
                decision = rate_limiter.check_bucket("desk_unauth", self.client_ip())
                if not decision.allowed:
                    return self.reply_rate_limited(decision)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            submission = path in ("/api/desk/submit", "/api/desk/submit-direct")
            limit = 262144 if submission or path == "/api/desk/assembly-complete" else 8192
            if not 1 <= size <= limit:
                return self.reply(413, b'{"error":"invalid request size"}')
            self.connection.settimeout(10)
            raw = _read_exact_body(self, size)
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError()
            if submission and size > 8192 and "files" not in body:
                return self.reply(413, b'{"error":"invalid request size"}')
            if path == "/api/desk/assembly-next" and slug == "goldbach":
                if not desk.signed(self.headers.get("X-Goldbach-Signature", ""), raw):
                    return self.reply(401, b"{}")
                start, after = body.get("after", ["", 0])
                if not isinstance(start, str) or type(after) is not int:
                    raise ValueError()
                plan = None
                for name in sorted(app.DESKS):
                    if name < start:
                        continue
                    scope = app.DESKS[name]
                    with scope.transaction() as conn:
                        plan = next(reductions.assembly_plans(conn, scope.gaps, after if name == start else 0), None)
                    if plan:
                        break
                status, result = 200, {"plan": plan, "cursor": [name, plan["run"]] if plan else ["", 0]}
            elif path == "/api/desk/assembly-complete" and slug == "goldbach":
                if not desk.signed(self.headers.get("X-Goldbach-Signature", ""), raw):
                    return self.reply(401, b"{}")
                scope = app.gap_desk(body["parent"])
                if not scope:
                    raise ValueError()
                external_state = scope.prefetch_external_state() if hasattr(scope, "prefetch_external_state") else None
                with scope.transaction(write=True) as conn:
                    stored = reductions.complete(conn, scope, body, external_state=external_state)
                if stored:
                    app.invalidate_desk_cache(scope, verdicts=True)
                status, result = (200, {"status": "stored"}) if stored else (409, {"error": "stale_plan"})
            elif path == "/api/desk/check-failed" and slug == "goldbach":
                if not desk.signed(self.headers.get("X-Goldbach-Signature", ""), raw):
                    return self.reply(401, b"{}")
                pr, head, run = body.get("pr"), body.get("head_sha"), body.get("run_id")
                if (
                    type(pr) is not int
                    or not 0 <= pr <= 9_999_999
                    or type(run) is not int
                    or not 1 <= run < 2**53
                    or not isinstance(head, str)
                    or not re.fullmatch(r"[a-f0-9]{40}", head)
                ):
                    raise ValueError()
                now = int(time.time())
                for scope in app.DESKS.values():
                    if scope.record_check_failure(pr, head, run, now):
                        app.invalidate_desk_cache(scope, soft=True)
                status, result = 200, {"status": "stored"}
            elif path in ("/api/desk/auth-device-start", "/api/desk/auth-device-poll"):
                status, result = self.github_device_post(desk, path, body)
            elif path == "/api/desk/reward-cutoff" and slug == "goldbach":
                if not desk.signed(self.headers.get("X-Goldbach-Signature", ""), raw):
                    return self.reply(401, b"{}")
                through = body.get("through")
                if type(through) is not int or through < 1:
                    return self.reply(400, b"{}")
                now = int(time.time())
                for scope in app.DESKS.values():
                    if scope.finalize_rewards(through, now):
                        app.invalidate_desk_cache(scope, verdicts=True)
                status, result = 200, {"stored": True}
            elif path == "/api/desk/pending" and slug == "goldbach":
                status, result = app.queue_pending(raw, self.headers)
            else:
                if (
                    path
                    in {
                        "/api/desk/authorize",
                        "/api/desk/proof-siblings",
                        "/api/desk/reward-receipt",
                        "/api/desk/publication-window",
                        "/api/desk/kernel-verified",
                        "/api/desk/diagnostic",
                        "/api/desk/supersede",
                        "/api/desk/moderation-event",
                        "/api/desk/published",
                        "/api/desk/cancel",
                    }
                    and slug == "goldbach"
                ):
                    gap = body.get("gap")
                    if isinstance(gap, str):
                        desk = app.gap_desk(gap) or app.DESK
                if path in {"/api/desk/claim", "/api/desk/submit", "/api/desk/submit-direct"}:
                    cp = getattr(app, "CONTROL_PLANE", None)
                    req_gap = body.get("gap")
                    if cp is not None and isinstance(req_gap, str) and hasattr(cp, "assembly_lock_info"):
                        lock_info = cp.assembly_lock_info(slug, req_gap)
                        if lock_info:
                            return self.reply(409, json.dumps(lock_info, ensure_ascii=False).encode())
                status, result = desk.dispatch(path, body, self.headers, str(self.client_ip()), raw)
                if path == "/api/desk/published" and status == 200:
                    app.invalidate_desk_cache(desk, verdicts=True)
                elif status == 200 and path == "/api/desk/supersede" and result.get("released"):
                    app.invalidate_desk_cache(desk)
                    app.BOARD_CACHE.invalidate_claim_counts(desk)
                elif (
                    status == 200
                    and path in {"/api/desk/display-register", "/api/desk/display-renew"}
                    and result.get("credited_now")
                ):
                    inv_rankings = getattr(app, "invalidate_rankings_cache", None)
                    if callable(inv_rankings):
                        inv_rankings(desk, soft=True)
                    else:
                        app.invalidate_desk_cache(desk, soft=True)
                elif status in (200, 201) and path in {
                    "/api/desk/claim",
                    "/api/desk/submit",
                    "/api/desk/submit-direct",
                    "/api/desk/release",
                    "/api/desk/cancel",
                    "/api/desk/authorize",
                    "/api/desk/recover",
                }:
                    app.BOARD_CACHE.invalidate_claim_counts(desk)
                if (
                    path == "/api/desk/cancel"
                    and status == 200
                    and isinstance(result, dict)
                    and result.get("submission_id")
                ):
                    cp = getattr(app, "CONTROL_PLANE", None)
                    if cp is not None:
                        try:
                            cancel_reason = (
                                "superseded_by_new_submission"
                                if result.get("reason") == "superseded"
                                else "cancelled_by_user"
                            )
                            cancelled_jobs = cp.cancel_desk_submission(
                                str(result["submission_id"]),
                                reason=cancel_reason,
                            )
                            result["ci_cancelled_jobs"] = cancelled_jobs
                        except Exception:
                            pass
                if path == "/api/desk/claim" and status == 201:
                    task = result["gap"]
                    result["route_id"] = app.TASK_ROUTE.get(task.get("route_parent", task["id"]), "unclassified")
                if status in (200, 201) and isinstance(result, dict):
                    cp = getattr(app, "CONTROL_PLANE", None)
                    if cp is not None and hasattr(cp.store, "active_hard_flag_for_task"):
                        hf_task_id = None
                        if path in ("/api/desk/prepare-task", "/api/desk/claim") and isinstance(result.get("gap"), dict):
                            hf_task_id = result["gap"].get("id")
                        elif path in ("/api/desk/display-register", "/api/desk/display-renew", "/api/desk/display-switch") and isinstance(result.get("gap"), str):
                            hf_task_id = result.get("gap")
                        if isinstance(hf_task_id, str) and hf_task_id:
                            try:
                                hf = cp.store.active_hard_flag_for_task(hf_task_id)
                            except Exception:
                                hf = None
                            if hf is not None:
                                if isinstance(result.get("gap"), dict):
                                    result["gap"] = {**result["gap"], "hard_flag": hf}
                                result["hard_flag"] = hf
                    if (
                        cp is not None
                        and path in ("/api/desk/prepare-task", "/api/desk/claim")
                        and isinstance(result.get("gap"), dict)
                        and "scoring_preview" not in result
                    ):
                        raw_pts = result["gap"].get("points")
                        if isinstance(raw_pts, int):
                            preview_handle = str(body.get("handle") or "").strip() if isinstance(body, dict) else ""
                            preview_uid = None
                            auth_hdr = self.headers.get("X-Goldbach-Auth")
                            if auth_hdr:
                                verified = verify_contributor_pass(app.SECRET, auth_hdr, int(time.time()))
                                if verified:
                                    preview_uid, preview_handle = verified[0], verified[1]
                            if preview_handle:
                                try:
                                    from .control_plane import scoring_tiers

                                    sp = scoring_tiers.evaluate_for_store(
                                        cp.store,
                                        handle=preview_handle,
                                        github_uid=preview_uid,
                                        task_raw_points=raw_pts,
                                        kind=str(result.get("kind") or (body.get("kind") if isinstance(body, dict) else "") or "prove"),
                                    )
                                    result["scoring_preview"] = sp
                                    if sp.get("reduced") and sp.get("warning"):
                                        result["scoring_warning"] = sp["warning"]
                                except Exception:
                                    pass
                if (
                    path == "/api/desk/status"
                    and status == 200
                    and isinstance(result, dict)
                    and result.get("submission_id")
                ):
                    cp = getattr(app, "CONTROL_PLANE", None)
                    if cp is not None:
                        try:
                            result.update(
                                cp.fetch_ci_v4_log_fields(
                                    desk_submission_id=str(result["submission_id"]),
                                    include_stage=True,
                                    use_cache=True,
                                )
                            )
                        except Exception:
                            pass
                if (
                    status == 200
                    and path in {"/api/desk/submit", "/api/desk/submit-direct"}
                    and isinstance(result, dict)
                    and result.get("upload_ticket")
                ):
                    ticket_info = verify_upload_ticket(app.SECRET, result["upload_ticket"], int(time.time()))
                    gap_id = ticket_info.get("gap") if isinstance(ticket_info, dict) else None
                    cp = getattr(app, "CONTROL_PLANE", None)
                    if cp is not None and isinstance(gap_id, str) and hasattr(cp, "assembly_lock_info"):
                        lock_info = cp.assembly_lock_info(slug, gap_id)
                        if lock_info:
                            return self.reply(409, json.dumps(lock_info, ensure_ascii=False).encode())
                    route_to_cp = (cp is not None and cp.dispatch_mode() == "v4") or (
                        isinstance(gap_id, str) and bool((desk.gaps.get(gap_id) or {}).get("dynamic"))
                    )
                    if route_to_cp:
                        parsed_up = urlsplit(str(result.get("upload_url") or ""))
                        if parsed_up.scheme and parsed_up.netloc:
                            result["upload_url"] = f"{parsed_up.scheme}://{parsed_up.netloc}/api/v1/desk-upload"
                        elif getattr(app, "PUBLIC_ORIGIN", ""):
                            result["upload_url"] = f"{str(app.PUBLIC_ORIGIN).rstrip('/')}/api/v1/desk-upload"
        except (ValueError, TypeError, KeyError, OSError):
            return self.reply(400, b'{"error":"invalid request body"}')
        except sqlite3.Error as error:
            app.METRICS.record_sqlite_error()
            emit_event("sqlite_error", level="ERROR", desk=slug, detail=f"desk_post: {error}")
            self.log_error("Desk unavailable: %s", error)
            return self.reply(503, b'{"error":"task desk temporarily unavailable"}')
        if status == 429 and path == "/api/desk/submit-direct" and result.get("retry_after_seconds"):
            return self.reply(status, json.dumps(result).encode(), retry_after=result["retry_after_seconds"])
        return self.reply(status, json.dumps(result, ensure_ascii=False).encode())

    def _post_verdict(self, desk):
        app = self.APP
        try:
            self.connection.settimeout(10)
            size = int(self.headers.get("Content-Length", "0"))
            if not 1 <= size <= 1024 * 1024:
                return self.reply(413, b"{}")
            body = _read_exact_body(self, size)
            signature = "sha256=" + hmac.new(app.SECRET, body, hashlib.sha256).hexdigest()
            supplied = self.headers.get("X-Goldbach-Signature", "").encode()
            if not hmac.compare_digest(signature.encode(), supplied):
                return self.reply(401, b"{}")
            record = json.loads(body)
            intake_now = None
            clock_header = self.headers.get("X-Goldbach-Intake-Time")
            if clock_header is not None:
                sample = re.fullmatch(r"([1-9][0-9]{0,14})\.([a-f0-9]{64})", clock_header)
                if not sample:
                    raise ValueError()
                message = f"intake:{signature.removeprefix('sha256=')}:{sample[1]}".encode("ascii")
                if not hmac.compare_digest(sample[2], hmac.new(app.SECRET, message, hashlib.sha256).hexdigest()):
                    return self.reply(401, b"{}")
                intake_now = int(sample[1])
            lemma = record["lemma_id"]
            verdict = record["verdict"]
            run_id = record["run_id"]
            attempt = record["run_attempt"]
            manifest = record["manifest"]
            folder_verdict = verdict == "ACCEPTED" and isinstance(manifest, dict) and "files" in manifest
            if size > 262144 and not folder_verdict:
                return self.reply(413, b"{}")
            files_digest = submission_files_digest(manifest["files"]) if folder_verdict else None
            head_sha = record.get("head_sha")
            if "head_sha" in record and (not isinstance(head_sha, str) or not re.fullmatch(r"[a-f0-9]{40}", head_sha)):
                raise ValueError()
            if "check_id" in record and (type(record["check_id"]) is not int or not 1 <= record["check_id"] < 2**53):
                raise ValueError()
            if type(run_id) is not int or run_id < 1 or type(attempt) is not int or attempt < 1:
                raise ValueError()
            if isinstance(lemma, str) and app.gap_desk(lemma):
                desk = app.gap_desk(lemma)
            elif not isinstance(lemma, str) or not re.fullmatch(r"L-goldbach-[a-z0-9-]+", lemma):
                raise ValueError()
            kind = record.get("kind", "prove")
            if kind not in reductions.KINDS or (kind != "prove" and not head_sha):
                raise ValueError()
            if verdict not in {"ACCEPTED", "REJECTED"}:
                raise ValueError()
            if verdict == "ACCEPTED":
                if kind == "cut":
                    reductions.validate_children(manifest["children"])
                    if "child_descriptions" in manifest:
                        labels = manifest["child_descriptions"]
                        if (
                            not isinstance(labels, list)
                            or len(labels) != len(manifest["children"])
                            or any(
                                d is not None
                                and (
                                    not isinstance(d, dict)
                                    or d.keys() != {"zh", "en"}
                                    or not all(isinstance(v, str) and 0 < len(v) <= 500 for v in d.values())
                                )
                                for d in labels
                            )
                        ):
                            raise ValueError()
                if (kind != "prove" or record.get("module")) and not any(
                    m["module"] == record.get("module") for m in manifest["rests_on"]
                ):
                    raise ValueError()
                if not manifest["rests_on"]:
                    raise ValueError()
                for key in ("rests_on", "defs"):
                    if not isinstance(manifest[key], list):
                        raise ValueError()
                    for entry in manifest[key]:
                        if not isinstance(entry["module"], str) or not re.fullmatch(r"[a-f0-9]{64}", entry["sha256"]):
                            raise ValueError()
            elif manifest is not None:
                raise ValueError()
        except (ValueError, KeyError, TypeError, OSError):
            return self.reply(400, b"{}")
        external_state = desk.prefetch_external_state() if verdict == "ACCEPTED" and kind in {"prove", "refute"} else None
        try:
            with desk.transaction(write=True) as conn:
                lease_row = conn.execute(
                    "SELECT pr, published_sha, source_sha256 FROM goldbach_leases WHERE run_id = ? AND gap = ? AND kind = ? "
                    "AND (? IS NULL OR head = ? OR published_sha = ?)"
                    " AND NOT EXISTS (SELECT 1 FROM goldbach_check_failures f WHERE f.run_id=goldbach_leases.run_id)"
                    " AND ((? = 'prove' AND (? IS NULL OR target_module IS NULL)) OR target_module = ?)",
                    (run_id, lemma, kind, head_sha, head_sha, head_sha, kind, record.get("module"), record.get("module")),
                ).fetchone()
                if (desk is not app.DESK or head_sha is not None) and lease_row is None:
                    return self.reply(409, b'{"error":"no matching authorized run"}')
                if folder_verdict and (lease_row is None or lease_row["source_sha256"] != files_digest):
                    return self.reply(409, b'{"error":"submission files digest mismatch"}')
                stored_record = record
                stored_body = body
                if lease_row is not None and lease_row["pr"] == 0 and verdict != "ACCEPTED":
                    stored_record = {k: v for k, v in record.items() if k not in {"head_sha", "check_id"}}
                    stored_body = json.dumps(stored_record, ensure_ascii=False, separators=(",", ":")).encode()
                ensure_verdicts_table(conn, desk.db_path)
                if (
                    verdict == "ACCEPTED"
                    and kind in {"prove", "refute"}
                    and not conn.execute("SELECT 1 FROM verdicts WHERE run_id=? AND attempt=?", (run_id, attempt)).fetchone()
                    and desk.conflicts_with_accepted_result(conn, lemma, kind)
                ):
                    emit_event("verdict_conflict", level="ERROR", desk=desk.slug, gap=lemma, run_id=run_id, kind=kind)
                    self.log_error("Conflicting accepted result requires maintainer review: %s run %s", lemma, run_id)
                    return self.reply(409, b'{"error":"opposing_result_requires_review"}')
                inserted = conn.execute("INSERT OR IGNORE INTO verdicts VALUES (?, ?, ?)", (run_id, attempt, stored_body))
                if inserted.rowcount == 1:
                    desk.record_verdict(record, conn, intake_now=intake_now, external_state=external_state)
                else:
                    existing = json.loads(
                        conn.execute("SELECT body FROM verdicts WHERE run_id=? AND attempt=?", (run_id, attempt)).fetchone()[0]
                    )
                    published_match = (
                        lease_row is not None
                        and lease_row["published_sha"]
                        and existing.get("head_sha") == lease_row["published_sha"]
                        and {k: v for k, v in existing.items() if k not in {"head_sha", "check_id"}}
                        == {k: v for k, v in stored_record.items() if k not in {"head_sha", "check_id"}}
                    )
                    if existing != stored_record and not published_match:
                        return self.reply(409, b'{"error":"conflicting verdict for this attempt"}')
        except sqlite3.Error as error:
            app.METRICS.record_sqlite_error()
            emit_event("sqlite_error", level="ERROR", desk=desk.slug, detail=f"verdict_store: {error}")
            self.log_error("Verdict store unavailable: %s", error)
            return self.reply(503, b'{"error":"verdict store temporarily unavailable"}')
        if inserted.rowcount == 1:
            if verdict == "ACCEPTED" and kind in {"prove", "refute"}:
                cp = getattr(app, "CONTROL_PLANE", None)
                if cp is not None and hasattr(cp.store, "supersede_pending_hard_flags"):
                    try:
                        cp.store.supersede_pending_hard_flags(lemma)
                    except Exception:
                        pass
            app.invalidate_desk_cache(desk, verdicts=True)
        self.reply(200, b'{"status":"stored"}')

    def afdian_webhook(self):
        """Afdian order notifications stay unconfirmed until the next API reconciliation confirms them."""
        app = self.APP
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = 0
        if not 1 <= size <= 8192:
            return self.reply(400, b'{"ec":400001,"em":"params incomplete"}')
        try:
            self.connection.settimeout(8)
            payload = json.loads(_read_exact_body(self, size))
            order = donations.verify_webhook(payload)
            with closing(connect_service(app.ZHIHU.db, timeout=30)) as db, db:
                donations.store_orders(db, [order], source="webhook", confirmed=0)
        except (ValueError, OSError) as exc:
            reason = str(exc)
            if reason == "unsigned":
                return self.reply(200, b'{"ec":200,"em":"unsigned"}')
            body = {"ec": 400005, "em": "sign validation failed"} if reason == "bad_signature" else {"ec": 400001, "em": "params incomplete"}
            return self.reply(200, json.dumps(body).encode())
        except sqlite3.Error as error:
            app.METRICS.record_sqlite_error()
            emit_event("sqlite_error", level="ERROR", detail=f"afdian_webhook: {error}")
            return self.reply(503, b'{"ec":500,"em":"storage unavailable"}')
        return self.reply(200, b'{"ec":200,"em":""}')

    def proofmesh_distributions_post(self):
        """ProofMesh score-report receiver (ProofMesh-org/ProofMesh#507, #540 contract shape).

        Verifies the per-member HMAC signature (X-PM-Uid / X-PM-Time /
        X-PM-Signature), plans server-authoritative awards from the submitted
        weights and records them in point_adjustments; pending / no_credit
        verdicts come from the existing credit-state checks.
        """
        if __package__ and __package__.startswith("deploy."):
            from .. import proofmesh_receiver as receiver
        else:
            import proofmesh_receiver as receiver

        # X4: three-DB / PG deployments run the receiver against the desk's own
        # scoped database (the same lifecycle transaction the desk writer uses);
        # the legacy single-DB path keeps the plain verdicts connection.
        # X5: this endpoint is unauthenticated except for the per-member
        # signature, so it must not be an unthrottled 401 oracle.
        # X5: the signature is computed over the raw request bytes; decode the
        # JSON body only after verification so a non-UTF-8 body cannot 500.
        app = self.APP
        rate_limiter = getattr(app, "RATE_LIMITER", None)
        if rate_limiter is not None:
            decision = rate_limiter.check_bucket("proofmesh_internal", self.client_ip())
            if not decision.allowed:
                return self.reply_rate_limited(decision)
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = 0
        if not 1 <= size <= 65536:
            return self.reply(400, b'{"error":"params incomplete"}')
        self.connection.settimeout(10)
        try:
            raw = _read_exact_body(self, size)
        except ValueError:
            return self.reply(400, b'{"error":"params incomplete"}')
        try:
            signer_uid = int(self.headers.get("X-PM-Uid", ""))
        except ValueError:
            return self.reply(401, b'{"error":"bad_signer"}')
        if signer_uid <= 0:
            return self.reply(401, b'{"error":"bad_signer"}')
        unix_time = self.headers.get("X-PM-Time", "")
        signature = self.headers.get("X-PM-Signature", "")
        if not receiver.signature_headers_valid(unix_time, signature):
            return self.reply(401, b'{"error":"bad_signature"}')
        db_path = getattr(self.APP, "ADMIN_DB_PATH", None) or getattr(self.APP, "DB", None)
        if db_path is None:
            return self.reply(503, b'{"error":"storage_unavailable"}')
        # Phase 1: verify HMAC on a bounded pooled read-only connection before
        # acquiring any write lock or write connection (prevents unauthenticated
        # RDS connection exhaustion).
        with closing(connect_service(db_path, timeout=30, read_only=True, pooled_read=True)) as rdb:
            rdb.row_factory = sqlite3.Row
            secret = receiver.lookup_signing_secret(rdb, signer_uid)
        if secret is None or not receiver.verify_signature(
            secret, "POST", "/api/internal/proofmesh/distributions", unix_time, raw, signature
        ):
            return self.reply(401, b'{"error":"bad_signature"}')
        try:
            batch = receiver.parse_batch(json.loads(raw.decode("utf-8")))
        except (ValueError, UnicodeDecodeError):
            return self.reply(400, b'{"error":"params incomplete"}')

        # Phase 2: queue writers in-process before checking out a pooled write
        # session, and run claim_batch inside an explicit BEGIN IMMEDIATE tx.
        from .desk.sqlite_util import db_write_lock

        now = int(time.time())
        try:
            with db_write_lock(db_path), closing(connect_service(db_path, timeout=30, pooled_write=True)) as db, db:
                db.row_factory = sqlite3.Row
                status, awards = receiver.claim_batch(db, batch, raw, now, signer_uid)
        except receiver.BatchForbidden:
            return self.reply(403, b'{"error":"forbidden"}')
        except receiver.BatchConflict:
            return self.reply(409, b'{"error":"batch_conflict"}')

        invalidate = getattr(app, "invalidate_desk_cache", None)
        if invalidate is not None and status == "posted":
            desks = getattr(app, "DESKS", None) or {}
            desk_slug = batch.get("desk") or ""
            desk_obj = desks.get(desk_slug)
            board_cache = getattr(app, "BOARD_CACHE", None)
            site_rankings = (
                getattr(board_cache, "site_rankings", None)
                if board_cache is not None
                else None
            )
            for target in (desk_obj, site_rankings):
                if target is None:
                    continue
                try:
                    invalidate(target, verdicts=False)
                except Exception:  # noqa: BLE001 - best-effort
                    emit_event(
                        "proofmesh_cache_invalidate_failed",
                        level="WARN",
                        desk=desk_slug,
                    )
        if status == "pending":
            return self.reply(200, b'{"status":"pending"}')
        if status == "no_credit":
            return self.reply(200, b'{"status":"no_credit","awards":[]}')
        if status == "reversed":
            return self.reply(
                200,
                json.dumps({"status": "reversed", "awards": []}).encode("utf-8"),
            )
        payload = json.dumps(
            {
                "status": "posted",
                "awards": [{"uid": uid, "points": points} for uid, points in awards],
            }
        ).encode("utf-8")
        return self.reply(200, payload)


    def do_POST(self):
        url = urlsplit(self.path)
        if url.path.startswith("/api/v1/"):
            return self.APP.CONTROL_PLANE.handle_request(self, "POST")
        if self.path == "/api/presence":
            rate_limiter = getattr(self.APP, "RATE_LIMITER", None)
            if rate_limiter is not None and not rate_limiter.check_origin(self.headers):
                if rate_limiter.should_emit_event("origin_rejected", self.client_ip(), bucket="public_presence"):
                    emit_event("origin_rejected", level="WARN", path="/api/presence")
                return self.reply(403, b'{"error":"forbidden_origin"}')
            visitor = self.headers.get("X-Goldbach-Visit", "")
            if not re.fullmatch(r"[0-9a-f]{32}", visitor):
                return self.reply(400, b'{"error":"invalid presence identifier"}')
            if rate_limiter is not None and not self.APP.PRESENCE.knows_visitor(visitor):
                decision = rate_limiter.check_bucket("public_presence_new", self.client_ip())
                if not decision.allowed:
                    return self.reply_rate_limited(decision)
            return self.reply_presence(visitor)
        if url.path == "/api/analytics/v2":
            return self.analytics_post()
        if url.path == "/api/track":
            return self.track_post()
        if url.path == "/api/sponsors/afdian":
            return self.afdian_webhook()
        if url.path == "/api/internal/proofmesh/distributions":
            return self.proofmesh_distributions_post()
        if self.path.startswith(ZHIHU_PATH + "/"):
            return self.zhihu_request(url.path)
        if url.path.endswith("/certificate"):
            desk, path, slug = self.scope(url.path)
            if desk is not None and path == "/certificate":
                return self._certificate_request(desk, slug, url)
        desk, path, slug = self.scope(self.path)
        if desk is not None and path.startswith("/api/desk/"):
            return self.desk_post(desk, path, slug)
        if slug != "goldbach" or path != "/api/verdict":
            return self.reply(404, b"{}")
        return self._post_verdict(desk)

    def do_PUT(self):
        url = urlsplit(self.path)
        if url.path.startswith("/api/v1/"):
            return self.APP.CONTROL_PLANE.handle_request(self, "PUT")
        return self.reply(405, b'{"error":"method_not_allowed"}')

    def do_PATCH(self):
        url = urlsplit(self.path)
        if url.path.startswith("/api/v1/"):
            return self.APP.CONTROL_PLANE.handle_request(self, "PATCH")
        return self.reply(404, b"{}")

    def do_DELETE(self):
        url = urlsplit(self.path)
        if url.path.startswith("/api/v1/"):
            return self.APP.CONTROL_PLANE.handle_request(self, "DELETE")
        return self.reply(404, b"{}")
