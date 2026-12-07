"""GitHub 贡献者设备认证与丢失租约 Gist 找回（AuthRecoverMixin）。

【设计意图】
从原 854 行 `leases.py` 中拆出独立的身份认证与自助找回流程，避免和核心认领/提交状态机互相干扰，便于单独审计认证限流与防爆破逻辑。

【核心实现】
- 贡献者长期通行证流程：`auth_challenge()` 签发挑战、`auth_verify()` 校验 Gist 并签发 90 天 `contributor_pass`。
- 丢失本地工作目录后的租约找回：`recover_challenge()`、`recover()`，配合 `_check_recover_rate_limit()` 实施单 IP 与全局防刷限流。
"""

import base64
import hashlib
import hmac
import re

if __package__ and __package__.startswith("deploy."):
    from ... import github_identity, reductions
else:
    import github_identity
    import reductions

from .protocol import (
    CONTRIBUTOR_PASS_SECONDS,
    LEASE_TOKEN,
    RECOVER_CHALLENGE_SECONDS,
    RECOVER_FAILURE_GLOBAL_LIMIT,
    RECOVER_FAILURE_IP_LIMIT,
    RELEASE_REASONS,
    _RECOVER_FAILURES,
    _RECOVER_LOCK,
    canonical_handle,
    contributor_pass,
    error,
    fleet_pass,
    positive_id,
)


def _check_recover_rate_limit(ip_key, now):
    with _RECOVER_LOCK:
        _RECOVER_FAILURES[:] = [item for item in _RECOVER_FAILURES if item[0] > now - 3600]
        if (
            len(_RECOVER_FAILURES) >= RECOVER_FAILURE_GLOBAL_LIMIT
            or sum(ip == ip_key for _, ip in _RECOVER_FAILURES) >= RECOVER_FAILURE_IP_LIMIT
        ):
            return error(429, "recover_rate_limit")
    return None


def _record_recover_failure(ip_key, now):
    with _RECOVER_LOCK:
        _RECOVER_FAILURES.append((now, ip_key))


class AuthRecoverMixin:
    @staticmethod
    def _unsubmitted_leases(conn, handle, now, gap=None, kind=None):
        query = """
            SELECT token_hash, gap, kind, claimed_at FROM goldbach_leases
            WHERE handle = ? AND expires_at > ? AND submitted_at IS NULL
              AND pr IS NULL AND +run_id IS NULL AND released_at IS NULL AND finished_at IS NULL
        """
        params = [handle, now]
        if gap is not None:
            query += " AND gap = ?"
            params.append(gap)
        if kind is not None:
            query += " AND kind = ?"
            params.append(kind)
        query += " ORDER BY claimed_at, token_hash"
        return conn.execute(query, params).fetchall()

    def _recovery_challenge(self, handle, expires, token_hashes, gap=None, kind=None):
        scope_digest = hashlib.sha256(",".join(sorted(token_hashes)).encode("ascii")).hexdigest()
        message = (
            f"desk/recover/v1/{self.slug}/{handle}/{expires}/{gap or '*'}/{kind or '*'}/{scope_digest}"
        ).encode("ascii")
        raw = hmac.new(self.secret, message, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    def _parse_recover_scope(self, body, client_ip):
        handle = canonical_handle(body.get("handle"))
        ip_key = self.network_key(client_ip)
        gap = body.get("gap")
        kind = body.get("kind")
        release_all = body.get("all", False)
        if (
            not handle
            or not ip_key
            or (gap is not None and not isinstance(gap, str))
            or not isinstance(release_all, bool)
        ):
            return None, error(400, "invalid_recover")
        if kind is not None and kind not in reductions.KINDS:
            return None, error(400, "invalid_kind")
        return (handle, ip_key, gap, kind, release_all), None

    def recover_challenge(self, body, client_ip, now):
        parsed, failure = self._parse_recover_scope(body, client_ip)
        if failure:
            return failure
        handle, _, gap, kind, release_all = parsed
        with self.transaction() as conn:
            rows = self._unsubmitted_leases(conn, handle, now, gap=gap, kind=kind)
        if not rows:
            return error(404, "no_unsubmitted_lease")
        if len(rows) > 1 and gap is None and not release_all:
            return 409, {
                "error": "multiple_unsubmitted_leases",
                "leases": [{"gap": r["gap"], "kind": r["kind"], "claimed_at": r["claimed_at"]} for r in rows],
            }
        expires = now + RECOVER_CHALLENGE_SECONDS
        challenge = self._recovery_challenge(
            handle, expires, [r["token_hash"] for r in rows], gap=gap, kind=kind
        )
        return 200, {
            "handle": handle,
            "expires_at": expires,
            "challenge": challenge,
            "filename": github_identity.PROOF_FILENAME,
            "proof_text": github_identity.proof_text(challenge, handle, purpose="lease_recover"),
            "leases": [{"gap": r["gap"], "kind": r["kind"], "claimed_at": r["claimed_at"]} for r in rows],
        }

    def recover(self, body, client_ip, now, fleet=None):
        parsed, failure = self._parse_recover_scope(body, client_ip)
        if failure:
            return failure
        handle, ip_key, gap, kind, release_all = parsed
        if fleet is not None:
            match = re.fullmatch(r"v1\.([0-9]{1,12})\.[a-f0-9]{64}", fleet)
            if (
                not match
                or int(match[1]) <= now
                or not hmac.compare_digest(fleet, fleet_pass(self.secret, handle, int(match[1])))
            ):
                return error(401, "invalid_fleet_pass")
            ip_key = "fleet:" + handle
        gist = body.get("gist")
        expires_at = body.get("expires_at")
        reason = body.get("reason", "abandoned")
        supplied_challenge = body.get("challenge")
        if not isinstance(gist, str) or len(gist) > 200 or not github_identity.GIST.fullmatch(gist.strip()):
            return error(400, "invalid_gist")
        if not positive_id(expires_at) or not isinstance(reason, str) or reason not in RELEASE_REASONS:
            return error(400, "invalid_recover")
        if not isinstance(supplied_challenge, str) or not LEASE_TOKEN.fullmatch(supplied_challenge):
            return error(400, "invalid_challenge")
        if expires_at <= now or expires_at > now + RECOVER_CHALLENGE_SECONDS:
            return error(410, "challenge_expired")

        with self.transaction() as conn:
            rows = self._unsubmitted_leases(conn, handle, now, gap=gap, kind=kind)
        if not rows:
            return error(404, "no_unsubmitted_lease")
        if len(rows) > 1 and gap is None and not release_all:
            return error(409, "multiple_unsubmitted_leases")
        expected_challenge = self._recovery_challenge(
            handle, expires_at, [r["token_hash"] for r in rows], gap=gap, kind=kind
        )
        if not hmac.compare_digest(supplied_challenge, expected_challenge):
            return error(409, "lease_state_changed")

        # Legitimate recoveries consume an existing lease (already bounded by claim limits),
        # so only failed Gist ownership checks count toward the anti-abuse quota.
        limited = _check_recover_rate_limit(ip_key, now)
        if limited is not None:
            return limited

        try:
            github_identity.verify_gist(gist, expected_challenge, handle, purpose="lease_recover")
        except github_identity.GithubProofError as exc:
            if exc.status == 422:
                _record_recover_failure(ip_key, now)
            return error(exc.status, exc.code)

        with self.transaction(write=True) as conn:
            current = self._unsubmitted_leases(conn, handle, now, gap=gap, kind=kind)
            if not current:
                return 200, {"released": True, "count": 0, "gaps": []}
            if len(current) > 1 and gap is None and not release_all:
                return error(409, "multiple_unsubmitted_leases")
            current_challenge = self._recovery_challenge(
                handle, expires_at, [r["token_hash"] for r in current], gap=gap, kind=kind
            )
            if not hmac.compare_digest(current_challenge, expected_challenge):
                return error(409, "lease_state_changed")
            updated = 0
            for row in current:
                cur = conn.execute("""
                    UPDATE goldbach_leases SET released_at = ?, release_reason = ?
                    WHERE token_hash = ? AND submitted_at IS NULL AND pr IS NULL
                      AND run_id IS NULL AND released_at IS NULL AND finished_at IS NULL
                """, (now, reason, row["token_hash"]))
                updated += cur.rowcount
        return 200, {"released": True, "count": updated, "gaps": [r["gap"] for r in current]}

    def _auth_challenge_token(self, handle, expires):
        message = f"desk/auth/v1/{handle}/{expires}".encode("ascii")
        raw = hmac.new(self.secret, message, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    def auth_challenge(self, body, client_ip, now):
        handle = canonical_handle(body.get("handle"))
        ip_key = self.network_key(client_ip)
        if not handle or not ip_key:
            return error(400, "invalid_auth")
        ban = self.ban_status(None, handle, now)
        if ban is not None:
            return 403, {
                "error": "account_banned",
                "reason": ban["reason"],
                "expires_at": ban["expires_at"],
                "permanent": ban["permanent"],
            }
        expires = now + RECOVER_CHALLENGE_SECONDS
        challenge = self._auth_challenge_token(handle, expires)
        return 200, {
            "handle": handle,
            "expires_at": expires,
            "challenge": challenge,
            "filename": github_identity.PROOF_FILENAME,
            "proof_text": github_identity.proof_text(challenge, handle, purpose="contributor_auth"),
        }

    def auth_verify(self, body, client_ip, now):
        handle = canonical_handle(body.get("handle"))
        ip_key = self.network_key(client_ip)
        gist = body.get("gist")
        expires_at = body.get("expires_at")
        supplied_challenge = body.get("challenge")
        if not handle or not ip_key:
            return error(400, "invalid_auth")
        if not isinstance(gist, str) or len(gist) > 200 or not github_identity.GIST.fullmatch(gist.strip()):
            return error(400, "invalid_gist")
        if not positive_id(expires_at) or not isinstance(supplied_challenge, str) or not LEASE_TOKEN.fullmatch(supplied_challenge):
            return error(400, "invalid_challenge")
        if expires_at <= now or expires_at > now + RECOVER_CHALLENGE_SECONDS:
            return error(410, "challenge_expired")
        expected_challenge = self._auth_challenge_token(handle, expires_at)
        if not hmac.compare_digest(supplied_challenge, expected_challenge):
            return error(401, "invalid_challenge")

        limited = _check_recover_rate_limit(ip_key, now)
        if limited is not None:
            return limited

        try:
            identity = github_identity.verify_gist(gist, expected_challenge, handle, purpose="contributor_auth")
        except github_identity.GithubProofError as exc:
            if exc.status == 422:
                _record_recover_failure(ip_key, now)
            return error(exc.status, exc.code)

        github_uid, _login = identity
        return self.issue_contributor_pass(github_uid, handle, now)

    def issue_contributor_pass(self, github_uid, handle, now):
        self.record_identity(github_uid, handle, now)
        ban = self.ban_status(github_uid, handle, now)
        if ban is not None:
            return 403, {
                "error": "account_banned",
                "reason": ban["reason"],
                "expires_at": ban["expires_at"],
                "permanent": ban["permanent"],
            }
        pass_expires = now + CONTRIBUTOR_PASS_SECONDS
        return 200, {
            "handle": handle,
            "github_uid": github_uid,
            "expires_at": pass_expires,
            "contributor_pass": contributor_pass(self.secret, github_uid, handle, pass_expires),
        }
