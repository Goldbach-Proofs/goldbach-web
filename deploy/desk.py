"""Goldbach 研究台门面入口（Facade）与 SQLite 事务基座。

【设计意图】
原 deploy/desk.py 长达 2,961 行，将建表 DDL、认领、认证找回、提交、核验裁决、风控封禁、积分排行和模型注册表全部揉在一起。
拆分后本文件只保留薄门面与事务封装，让各业务领域彼此隔离（例如改积分规则不再触碰认领或核验主路径）。

【核心实现】
- 提供 `Desk` 门面类，通过多继承装配 8 个业务 Mixin（Moderation / Rewards / Display / AuthRecover / Claim / Submissions / Verdicts / Scoring）。
- 提供 SQLite 事务上下文 `transaction()` / `moderation_tx()`、独立报备库 `display_db`、网络标识哈希 `network_key()`、Webhook 验签 `signed()` 以及 `/api/desk/*` 路由分发 `dispatch()`。
- 通过 `_DeskModuleView` 向后兼容所有历史重导出与测试期 `unittest.mock.patch("deploy.desk.*")` 补丁。
"""

from contextlib import closing, contextmanager, nullcontext
import hashlib
import hmac
import ipaddress
import os
from pathlib import Path
import sqlite3
import time

if __package__:
    from . import github_identity, reductions
    from .web.desk import auth_recover as _auth_recover, three_db as _three_db
    from .web.desk import claim as _claim
    from .web.desk import display as _display
    from .web.desk import models as _models
    from .web.desk import moderation as _moderation
    from .web.desk import protocol as _protocol
    from .web.desk import rewards as _rewards
    from .web.desk import schema as _schema
    from .web.desk import scoring as _scoring
    from .web.desk import submissions as _submissions
    from .web.desk import verdicts as _verdicts
else:
    import github_identity as github_identity
    import reductions
    from web.desk import auth_recover as _auth_recover, three_db as _three_db
    from web.desk import claim as _claim
    from web.desk import display as _display
    from web.desk import models as _models
    from web.desk import moderation as _moderation
    from web.desk import protocol as _protocol
    from web.desk import rewards as _rewards
    from web.desk import schema as _schema
    from web.desk import scoring as _scoring
    from web.desk import submissions as _submissions
    from web.desk import verdicts as _verdicts

if __package__:
    from .web.desk import wallet as _wallet
else:
    from web.desk import wallet as _wallet

# Re-export protocol constants and pure helpers for backward compatibility.
NO_RESEARCH_DEADLINE = _protocol.NO_RESEARCH_DEADLINE
WORKBENCH_WINDOW = _protocol.WORKBENCH_WINDOW
SUBMISSION_SECONDS = _protocol.SUBMISSION_SECONDS
CHECK_SECONDS = _protocol.CHECK_SECONDS
RECOVER_CHALLENGE_SECONDS = _protocol.RECOVER_CHALLENGE_SECONDS
CONTRIBUTOR_PASS_SECONDS = _protocol.CONTRIBUTOR_PASS_SECONDS
UPLOAD_TICKET_SECONDS = _protocol.UPLOAD_TICKET_SECONDS
STRIKE_DECAY_SECONDS = _protocol.STRIKE_DECAY_SECONDS
STRIKE_LEVEL4_DECAY_SECONDS = _protocol.STRIKE_LEVEL4_DECAY_SECONDS
TEMP_BAN_SECONDS = _protocol.TEMP_BAN_SECONDS
DEFAULT_UPLOAD_URL = _protocol.DEFAULT_UPLOAD_URL
NETWORK_ACTIVE_LIMIT = _protocol.NETWORK_ACTIVE_LIMIT
NETWORK_HOURLY_LIMIT = _protocol.NETWORK_HOURLY_LIMIT
RECOVER_FAILURE_IP_LIMIT = _protocol.RECOVER_FAILURE_IP_LIMIT
RECOVER_FAILURE_GLOBAL_LIMIT = _protocol.RECOVER_FAILURE_GLOBAL_LIMIT
_RECOVER_LOCK = _protocol._RECOVER_LOCK
_RECOVER_FAILURES = _protocol._RECOVER_FAILURES
FLEET_ACTIVE_LIMIT = _protocol.FLEET_ACTIVE_LIMIT
QUEUE_BATCH = _protocol.QUEUE_BATCH
QUEUE_RETRY_SECONDS = _protocol.QUEUE_RETRY_SECONDS
HANDLE = _protocol.HANDLE
HEAD = _protocol.HEAD
SHA256_HEX = _protocol.SHA256_HEX
LEASE_TOKEN = _protocol.LEASE_TOKEN
TOKEN = _protocol.TOKEN
RELEASE_REASONS = _protocol.RELEASE_REASONS

canonical_handle = _protocol.canonical_handle
positive_id = _protocol.positive_id
nonneg_id = _protocol.nonneg_id
fleet_pass = _protocol.fleet_pass
contributor_pass = _protocol.contributor_pass
verify_contributor_pass = _protocol.verify_contributor_pass
sign_upload_ticket = _protocol.sign_upload_ticket
verify_upload_ticket = _protocol.verify_upload_ticket
effective_strikes = _protocol.effective_strikes
error = _protocol.error

# Re-export model/harness registries and classification helpers.
HARNESS_NAMES = _models.HARNESS_NAMES
HISTORICAL_HARNESSES = _models.HISTORICAL_HARNESSES
AGENT_LABEL = _models.AGENT_LABEL
UUID_PREFIX = _models.UUID_PREFIX
CHANNEL_SUFFIX = _models.CHANNEL_SUFFIX
BEDROCK_REGION_PREFIX = _models.BEDROCK_REGION_PREFIX
GATEWAY_PREFIXES = _models.GATEWAY_PREFIXES
HUB_PREFIXES = _models.HUB_PREFIXES
GPT_VARIANT = _models.GPT_VARIANT
MODEL_ALIASES_FILE = _models.MODEL_ALIASES_FILE
MODEL_NAME_ALIASES = _models.MODEL_NAME_ALIASES
MODEL_EXACT_ALIASES = _models.MODEL_EXACT_ALIASES
MODEL_REGISTRY = _models.MODEL_REGISTRY
HARNESS_ICONS = _models.HARNESS_ICONS
MODEL_CATALOG = _models.MODEL_CATALOG
MODEL_PROVIDERS = _models.MODEL_PROVIDERS

_load_model_aliases = _models._load_model_aliases
strip_uuid_prefix = _models.strip_uuid_prefix
model_ranking_name = _models.model_ranking_name
parse_model_id = _models.parse_model_id
model_provider = _models.model_provider
provider_brand_icon = _models.provider_brand_icon
harness_brand_icon = _models.harness_brand_icon
model_brand_icon = _models.model_brand_icon
model_catalog_payload = _models.model_catalog_payload
agent_metadata = _models.agent_metadata


class _DeskModuleView:
    """Live view over this desk module's globals so unittest.mock patches propagate into mixins."""

    __slots__ = ("_ns",)

    def __init__(self, ns):
        self._ns = ns

    def __getattr__(self, name):
        try:
            return self._ns[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


_DESK_MOD = _DeskModuleView(globals())


class Desk(
    _moderation.ModerationMixin,
    _rewards.RewardsMixin,
    _display.DisplayMixin,
    _auth_recover.AuthRecoverMixin,
    _claim.ClaimMixin,
    _submissions.SubmissionsMixin,
    _verdicts.VerdictsMixin,
    _scoring.ScoringMixin,
    _wallet.WalletMixin,
):
    _DESK_MOD = _DESK_MOD

    @classmethod
    def from_three_db(cls, directory, gaps, secret, *, slug="goldbach", upload_url=None,
                      openings=None, sync_catalogue=False):
        """Bind to a workspace directory or the site's already verified Lifecycle."""
        if __package__:
            from .web.desk.three_db_lifecycle import Lifecycle
        else:
            from web.desk.three_db_lifecycle import Lifecycle
        # The binding holds the expected workspace identity, never a connection.
        # Each desk transaction still validates its own connection against it.
        lifecycle = directory if isinstance(directory, Lifecycle) else Lifecycle(directory)
        return cls(lifecycle.core_path, gaps, secret, openings, slug=slug, upload_url=upload_url,
                   _lifecycle=lifecycle, _sync_catalogue=sync_catalogue)

    def __init__(self, db_path, gaps, secret, openings=None, *, slug="goldbach", upload_url=None,
                 _lifecycle=None, _sync_catalogue=False):
        if _lifecycle is None:
            if __package__:
                from .web.three_db_guard import reject_three_db_target
            else:
                from web.three_db_guard import reject_three_db_target
            reject_three_db_target(db_path)
        self.slug = slug
        self.db_path = db_path
        self.upload_url = upload_url or os.environ.get("GOLDBACH_UPLOAD_URL", DEFAULT_UPLOAD_URL)
        self.gaps = {gap["id"]: {**gap, "parallel": gap.get("parallel") is not False} for gap in gaps}
        self.statement_hashes = {
            gap_id: hashlib.sha256(gap["statement"].encode("utf-8")).hexdigest()
            for gap_id, gap in self.gaps.items()
        }
        statements = {}
        for gap_id, gap in self.gaps.items():
            statements.setdefault(gap["statement"], []).append(gap_id)
        self.refutation_targets = {}
        for gap_id, gap in self.gaps.items():
            statement = gap["statement"]
            if statement.startswith("¬ (") and statement.endswith(")"):
                targets = statements.get(statement[3:-1], [])
                if len(targets) == 1:
                    self.refutation_targets[gap_id] = targets[0]
        self.secret = secret
        self.external_resolved_fn = None
        self.prefetch_resolved_fn = None
        self.external_refuted_fn = None
        self.external_pending_fn = None
        self.global_graph_fn = None
        self.three_db_lifecycle = _lifecycle
        if _lifecycle is not None:
            self.display_db = _lifecycle.activity_path
            self.moderation_db = _lifecycle.core_path
            self.openings, self.refutation_targets = _three_db.catalogue_bindings(
                self, openings, sync=_sync_catalogue,
            )
            return
        self.display_db = Path(db_path).with_name("task-display.sqlite3")
        _schema.init_display_db(self.display_db)
        self.moderation_db = Path(db_path).with_name("actor-moderation.sqlite3")
        _schema.init_moderation_db(self.moderation_db)
        _schema.init_desk_db(self, openings)

    def prefetch_external_state(self):
        """Coalesce cross-desk reads before taking a database connection or writer lock."""
        return self._external_state(self.prefetch_resolved_fn or self.external_resolved_fn)

    def _external_state(self, resolved_fn):
        ext_resolved = resolved_fn() if resolved_fn is not None else set()
        ext_refuted = self.external_refuted_fn() if self.external_refuted_fn is not None else set()
        return ext_resolved, ext_refuted, self.global_graph()

    def all_resolved_gaps(self, conn):
        local = self.resolved_gaps(conn)
        return local | self.external_resolved_fn() if self.external_resolved_fn is not None else local

    def all_refuted_gaps(self, conn, local_refs=None):
        local = set(local_refs) if local_refs is not None else set(reductions.refutations(conn).keys())
        return local | self.external_refuted_fn() if self.external_refuted_fn is not None else local

    def global_graph(self):
        return self.global_graph_fn() if self.global_graph_fn is not None else (self.gaps, None)

    def superseded_static_gaps(self, all_resolved, all_refuted=frozenset(), *, global_graph=None):
        gg, gd = global_graph if global_graph is not None else self.global_graph()
        return reductions.superseded_static_tasks(
            self.gaps, all_resolved, global_gaps=gg, global_dependents=gd, refuted_ids=all_refuted,
        )

    def dispatch_context(self, conn, gaps, refs, *, external_state=None):
        proved, refuted = self.resolution_sets(conn, refs)
        if external_state is not None:
            ext_resolved, ext_refuted, (gg, gd) = external_state
        else:
            ext_resolved = self.external_resolved_fn() if self.external_resolved_fn is not None else set()
            ext_refuted = self.external_refuted_fn() if self.external_refuted_fn is not None else set()
            gg, gd = self.global_graph()
        all_resolved = proved | ext_resolved
        all_refuted = refuted | ext_refuted
        superseded = reductions.superseded_static_tasks(
            self.gaps, all_resolved, global_gaps=gg, global_dependents=gd, refuted_ids=all_refuted,
        )
        metrics = reductions.task_dispatch_metrics(
            gaps, all_resolved, all_refuted, reductions.live_cut_children(conn),
            global_gaps=gg, global_dependents=gd, superseded_ids=superseded,
        )
        return proved, superseded, metrics

    @contextmanager
    def transaction(self, write=False):
        if self.three_db_lifecycle is not None:
            with _three_db.transaction(self.three_db_lifecycle, self.slug, write=write) as conn:
                yield conn
            return
        lock = _schema.db_write_lock(self.db_path) if write else nullcontext()
        with lock, closing(sqlite3.connect(self.db_path, timeout=30)) as conn, conn:
            conn.row_factory = sqlite3.Row
            _schema.configure_connection(conn, timeout_ms=30000, write=write)
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn

    @contextmanager
    def moderation_tx(self, write=False):
        lock = _schema.db_write_lock(self.moderation_db) if write else nullcontext()
        lifecycle = self.three_db_lifecycle
        if lifecycle is not None:
            with lock, lifecycle._db(lifecycle.core_path, "moderation" if write else None) as conn:
                yield conn
            return
        with lock, closing(sqlite3.connect(self.moderation_db, timeout=30)) as conn, conn:
            conn.row_factory = sqlite3.Row
            _schema.configure_connection(conn, timeout_ms=30000, write=write)
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn

    def network_key(self, client_ip):
        try:
            addr = ipaddress.ip_address(client_ip)
        except ValueError:
            return None
        addr = getattr(addr, "ipv4_mapped", None) or addr
        network = str(addr) if addr.version == 4 else str(ipaddress.IPv6Network((addr, 64), strict=False))
        return hmac.new(self.secret, b"desk network:" + network.encode("ascii"), hashlib.sha256).hexdigest()

    def signed(self, supplied, raw_body):
        expected = "sha256=" + hmac.new(self.secret, raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected.encode("ascii"), supplied.encode("utf-8"))

    def dispatch(self, path, body, headers, client_ip, raw_body):
        if not isinstance(body, dict):
            return error(400, "invalid_json")
        now = int(time.time())
        if path == "/api/desk/claim":
            return self.claim(body, client_ip, now, headers.get("X-Goldbach-Fleet"), headers.get("X-Goldbach-Auth"))
        if path == "/api/desk/points-wallet":
            return self.wallet_status(headers.get("X-Goldbach-Auth"), now)
        if path == "/api/desk/reward-receipt":
            return self.reward_receipt(body, headers.get("X-Goldbach-Signature", ""), raw_body, now)
        if path == "/api/desk/publication-window":
            return self.publication_window(body, headers.get("X-Goldbach-Signature", ""), raw_body, now)
        if path == "/api/desk/prepare-task":
            external_state = self._prefetch_external_for_gap(body.get("gap"))
            with self.transaction() as conn:
                return self.direct_task(conn, body, now, external_state=external_state)
        if path == "/api/desk/submit-direct":
            return self.submit_direct(body, headers.get("Authorization", ""), headers.get("X-Goldbach-Auth"), client_ip, now)
        if path in {"/api/desk/display-register", "/api/desk/display-renew", "/api/desk/display-switch"}:
            return self.display_lease(path.rsplit("-", 1)[1], body, headers.get("X-Goldbach-Auth"), now,
                                      realtime=True)
        if path == "/api/desk/auth-challenge":
            return self.auth_challenge(body, client_ip, now)
        if path == "/api/desk/auth-verify":
            return self.auth_verify(body, client_ip, now)
        if path == "/api/desk/recover-challenge":
            return self.recover_challenge(body, client_ip, now)
        if path == "/api/desk/recover":
            return self.recover(body, client_ip, now, headers.get("X-Goldbach-Fleet"))
        if path == "/api/desk/pending":
            if not self.signed(headers.get("X-Goldbach-Signature", ""), raw_body):
                return error(401, "invalid_signature")
            return self.pending(now)
        if path == "/api/desk/authorize":
            return self.authorize(body, headers.get("X-Goldbach-Signature", ""), raw_body, now)
        if path == "/api/desk/proof-siblings":
            return self.proof_siblings(body, headers.get("X-Goldbach-Signature", ""), raw_body)
        if path == "/api/desk/kernel-verified":
            return self.kernel_verified(body, headers.get("X-Goldbach-Signature", ""), raw_body, now)
        if path == "/api/desk/diagnostic":
            return self.record_diagnostic(body, headers.get("X-Goldbach-Signature", ""), raw_body, now)
        if path == "/api/desk/supersede":
            return self.record_superseded(body, headers.get("X-Goldbach-Signature", ""), raw_body, now)
        if path == "/api/desk/moderation-event":
            return self.record_moderation_event(body, headers.get("X-Goldbach-Signature", ""), raw_body, now)
        if path == "/api/desk/published":
            return self.record_published(body, headers.get("X-Goldbach-Signature", ""), raw_body, now)
        if path == "/api/desk/status":
            return self.lease_status(headers.get("Authorization", ""), now)
        if path == "/api/desk/cancel":
            return self.cancel_submission_lease(
                body,
                headers.get("Authorization", ""),
                now,
                auth=headers.get("X-Goldbach-Auth"),
                fleet=headers.get("X-Goldbach-Fleet"),
            )
        if path in {
            "/api/desk/beat",
            "/api/desk/release",
            "/api/desk/submit",
            "/api/desk/workbench-poll",
            "/api/desk/workbench-close",
        }:
            return self.update_lease(
                path.rsplit("/", 1)[1],
                body,
                headers.get("Authorization", ""),
                now,
                auth=headers.get("X-Goldbach-Auth"),
                fleet=headers.get("X-Goldbach-Fleet"),
            )
        return error(404, "unknown_endpoint")
