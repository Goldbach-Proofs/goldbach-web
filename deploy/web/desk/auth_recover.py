"""GitHub 贡献者设备认证与丢失租约 Gist 找回（AuthRecoverMixin）。

【设计意图】
从原 854 行 `leases.py` 中拆出独立的身份认证与自助找回流程，避免和核心认领/提交状态机互相干扰，便于单独审计认证限流与防爆破逻辑。

【核心实现】
- 贡献者长期通行证流程：`auth_challenge()` 签发挑战、`auth_verify()` 校验 Gist 并签发 90 天 `contributor_pass`。
- 丢失本地工作目录后的租约找回：`recover_challenge()`、`recover()`，配合 `_check_recover_rate_limit()` 实施单 IP、单 handle 与全局防刷限流（缺失 gist 只记单 IP）。
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3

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
        # Missing-gist failures are not credential guessing: they count only
        # against the source network, so an attacker spending free challenges
        # on nonexistent gists cannot fill the global bucket and 429 every
        # other user for an hour (#138). The global bucket keeps guarding the
        # unauthenticated GitHub egress quota from guessing storms.
        guessing = [item for item in _RECOVER_FAILURES if item[2]]
        if (
            len(guessing) >= RECOVER_FAILURE_GLOBAL_LIMIT
            or sum(ip == ip_key for _, ip, _ in _RECOVER_FAILURES) >= RECOVER_FAILURE_IP_LIMIT
        ):
            return error(429, "recover_rate_limit")
    return None


def _record_recover_failure(ip_key, now, guessing):
    with _RECOVER_LOCK:
        _RECOVER_FAILURES.append((now, ip_key, guessing))


class AuthRecoverMixin:
    @staticmethod
    def _unsubmitted_leases(conn, handle, now, gap=None, kind=None, claimed_before=None):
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
        if claimed_before is not None:
            query += " AND claimed_at <= ?"
            params.append(claimed_before)
        query += " ORDER BY claimed_at, token_hash"
        return conn.execute(query, params).fetchall()

    def _recovery_challenge_mac(self, handle, expires, nonce, gap=None, kind=None, release_all=False):
        payload = json.dumps(
            ["desk/recover/v2", self.slug, handle, expires, gap, kind, bool(release_all), nonce.hex()],
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return hmac.new(self.secret, payload, hashlib.sha256).digest()[:20]

    def _recovery_challenge(self, handle, expires, gap=None, kind=None, release_all=False):
        # Pack a 12-byte random nonce and 20-byte HMAC into 32 bytes (43 base64url chars),
        # so recover_challenge stays stateless without querying lease rows.
        nonce = secrets.token_bytes(12)
        mac = self._recovery_challenge_mac(
            handle, expires, nonce, gap=gap, kind=kind, release_all=release_all
        )
        return base64.urlsafe_b64encode(nonce + mac).rstrip(b"=").decode("ascii")

    def _verify_recovery_challenge(
        self, supplied_challenge, handle, expires, gap=None, kind=None, release_all=False
    ):
        try:
            raw = base64.urlsafe_b64decode(supplied_challenge + "=")
        except ValueError:
            return None
        if len(raw) != 32:
            return None
        canonical = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
        if not hmac.compare_digest(supplied_challenge, canonical):
            return None
        nonce, supplied_mac = raw[:12], raw[12:]
        expected_mac = self._recovery_challenge_mac(
            handle, expires, nonce, gap=gap, kind=kind, release_all=release_all
        )
        if not hmac.compare_digest(supplied_mac, expected_mac):
            return None
        return hashlib.sha256(raw).hexdigest()

    def _parse_recover_scope(self, body, client_ip):
        handle = canonical_handle(body.get("handle"))
        ip_key = self.network_key(client_ip)
        gap = body.get("gap")
        kind = body.get("kind")
        release_all = body.get("all", False)
        if (
            not handle
            or not ip_key
            or (gap is not None and (not isinstance(gap, str) or not gap or len(gap) > 200))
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
        expires = now + RECOVER_CHALLENGE_SECONDS
        challenge = self._recovery_challenge(
            handle, expires, gap=gap, kind=kind, release_all=release_all
        )
        return 200, {
            "handle": handle,
            "expires_at": expires,
            "challenge": challenge,
            "filename": github_identity.PROOF_FILENAME,
            "proof_text": github_identity.proof_text(challenge, handle, purpose="lease_recover"),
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

        challenge_hash = self._verify_recovery_challenge(
            supplied_challenge, handle, expires_at, gap=gap, kind=kind, release_all=release_all
        )
        if challenge_hash is None:
            return error(401, "invalid_challenge")

        # Legitimate recoveries consume an existing lease (already bounded by claim limits),
        # so only failed Gist ownership checks count toward the anti-abuse quota.
        limited = _check_recover_rate_limit(ip_key, now)
        if limited is not None:
            return limited

        with self.transaction() as conn:
            if conn.execute(
                "SELECT 1 FROM consumed_recover_challenges WHERE challenge_hash = ?",
                (challenge_hash,),
            ).fetchone():
                return error(409, "challenge_already_used")

        try:
            github_identity.verify_gist(gist, supplied_challenge, handle, purpose="lease_recover")
        except github_identity.GithubProofError as exc:
            if exc.status == 422:
                _record_recover_failure(ip_key, now, not exc.gist_missing)
            return error(exc.status, exc.code)

        with self.transaction(write=True) as conn:
            conn.execute("DELETE FROM consumed_recover_challenges WHERE expires_at <= ?", (now,))
            inserted = conn.execute(
                """INSERT INTO consumed_recover_challenges(challenge_hash, expires_at, consumed_at)
                   VALUES (?, ?, ?) ON CONFLICT(challenge_hash) DO NOTHING""",
                (challenge_hash, expires_at, now),
            )
            if inserted.rowcount == 0 and conn.execute(
                "SELECT 1 FROM consumed_recover_challenges WHERE challenge_hash = ?", (challenge_hash,)
            ).fetchone():
                return error(409, "challenge_already_used")
            if inserted.rowcount != 1:
                raise sqlite3.IntegrityError("recovery challenge was not recorded")
            issued_at = expires_at - RECOVER_CHALLENGE_SECONDS
            current = self._unsubmitted_leases(
                conn, handle, now, gap=gap, kind=kind, claimed_before=issued_at
            )
            if not current:
                return error(404, "no_unsubmitted_lease")
            if len(current) > 1 and gap is None and not release_all:
                return 409, {
                    "error": "multiple_unsubmitted_leases",
                    "lease_count": len(current),
                    "leases": [
                        {"gap": r["gap"], "kind": r["kind"], "claimed_at": r["claimed_at"]}
                        for r in current
                    ],
                }
            updated = 0
            for row in current:
                cur = conn.execute("""
                    UPDATE goldbach_leases SET released_at = ?, release_reason = ?
                    WHERE token_hash = ? AND submitted_at IS NULL AND pr IS NULL
                      AND run_id IS NULL AND released_at IS NULL AND finished_at IS NULL
                """, (now, reason, row["token_hash"]))
                if cur.rowcount != 1:
                    raise sqlite3.IntegrityError("recovery did not release exactly one selected lease")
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
                _record_recover_failure(ip_key, now, not exc.gist_missing)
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
