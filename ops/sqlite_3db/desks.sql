-- 在含平台表且已启用外键的空白研究桌目标上执行，复用 desks.slug。
-- 每桌五类编号取旧序列与原最大编号的较大值，缺表或空表仍需登记。
CREATE TABLE desk_sequences (
    desk TEXT NOT NULL REFERENCES desks(slug),
    entity TEXT NOT NULL CHECK (entity IN
        ('goldbach_leases', 'point_adjustments', 'additional_proofs', 'dynamic_task_audit', 'reward_pools')),
    last_id INTEGER NOT NULL CHECK (typeof(last_id) = 'integer' AND last_id >= 0),
    PRIMARY KEY (desk, entity)
);

-- 分配编号与业务 INSERT 必须放在同一个写事务中。
-- UPDATE desk_sequences SET last_id = last_id + 1
-- WHERE desk = :desk AND entity = :entity RETURNING last_id;
-- 若没有返回一行，应中止事务。业务代码显式写入 id 或 seq。

-- 任务领取、授权、核验
CREATE TABLE goldbach_leases (
    desk TEXT NOT NULL REFERENCES desks(slug),
    -- 保留旧桌的 rowid，分页与先后顺序均使用 (desk, lease_seq)。
    lease_seq INTEGER NOT NULL CHECK (typeof(lease_seq) = 'integer'),
    token_hash TEXT NOT NULL,
    gap TEXT NOT NULL,
    statement_sha256 TEXT NOT NULL,
    handle TEXT NOT NULL,
    ip_key TEXT NOT NULL,
    claimed_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    absolute_expires_at INTEGER NOT NULL,
    pr INTEGER,
    head TEXT,
    submitted_at INTEGER,
    run_id INTEGER,
    checking_at INTEGER,
    released_at INTEGER,
    release_reason TEXT,
    finished_at INTEGER,
    verdict TEXT CHECK (verdict IN ('ACCEPTED', 'REJECTED')),
    last_polled_at INTEGER,
    model TEXT NOT NULL DEFAULT 'unknown',
    harness TEXT NOT NULL DEFAULT 'unknown',
    harness_version TEXT NOT NULL DEFAULT 'unknown',
    agent_reported INTEGER NOT NULL DEFAULT 0,
    points INTEGER,
    kind TEXT NOT NULL DEFAULT 'prove',
    target_module TEXT,
    github_uid INTEGER,
    source_sha256 TEXT,
    kproof_sha256 TEXT,
    kernel_verified_at INTEGER,
    private_diagnostic TEXT,
    published_sha TEXT,
    superseded_by TEXT,
    superseded_run_id INTEGER,
    superseded_head TEXT,
    reward_pool_id INTEGER,
    received_at INTEGER,
    receipt_id TEXT,
    direct_submission INTEGER NOT NULL DEFAULT 0,
    reasoning_effort TEXT,
    token_usage BIGINT,
    task_time_ms BIGINT,
    PRIMARY KEY (desk, token_hash),
    UNIQUE (desk, lease_seq),
    UNIQUE (desk, run_id)
);
CREATE UNIQUE INDEX goldbach_leases_authorized_head
    ON goldbach_leases(desk, pr, head) WHERE run_id IS NOT NULL;
CREATE UNIQUE INDEX shared_receipt
    ON goldbach_leases(desk, receipt_id) WHERE receipt_id IS NOT NULL;
CREATE INDEX goldbach_leases_ip_time ON goldbach_leases(desk, ip_key, claimed_at);
CREATE INDEX lease_target_module ON goldbach_leases(desk, target_module);
-- 包含 pr = 0 的直提回调。尚未登记 run_id 的租约也需要定位。
CREATE INDEX lease_pr_head ON goldbach_leases(desk, pr, head);
CREATE INDEX lease_gap_proof ON goldbach_leases(desk, gap, statement_sha256, kind) WHERE pr > 0;
CREATE INDEX goldbach_leases_gap ON goldbach_leases(desk, gap);
CREATE INDEX goldbach_leases_gap_open
    ON goldbach_leases(desk, gap, expires_at, submitted_at, reward_pool_id, received_at)
    WHERE released_at IS NULL AND finished_at IS NULL;
CREATE INDEX goldbach_leases_active ON goldbach_leases(desk, expires_at, gap, submitted_at, run_id)
    WHERE released_at IS NULL AND finished_at IS NULL;
CREATE INDEX goldbach_leases_refutations ON goldbach_leases(desk, run_id DESC)
    WHERE kind = 'refute' AND verdict = 'ACCEPTED';
CREATE INDEX goldbach_leases_accepted ON goldbach_leases(desk, verdict, kind, finished_at)
    WHERE verdict = 'ACCEPTED' AND run_id IS NOT NULL;
CREATE INDEX pool_submissions ON goldbach_leases(desk, reward_pool_id, received_at);

CREATE TABLE verdicts (
    desk TEXT NOT NULL REFERENCES desks(slug),
    run_id INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    body BLOB,
    PRIMARY KEY (desk, run_id, attempt)
);
CREATE INDEX accepted_lemma
    ON verdicts(desk, json_extract(CAST(body AS TEXT), '$.lemma_id'), run_id, attempt)
    WHERE json_extract(CAST(body AS TEXT), '$.verdict') = 'ACCEPTED';
CREATE INDEX accepted_proved_lemma
    ON verdicts(desk, json_extract(CAST(body AS TEXT), '$.lemma_id'))
    WHERE json_extract(CAST(body AS TEXT), '$.verdict') = 'ACCEPTED'
    AND COALESCE(json_extract(CAST(body AS TEXT), '$.kind'), 'prove') = 'prove';

CREATE TABLE goldbach_check_failures (
    desk TEXT NOT NULL REFERENCES desks(slug),
    run_id INTEGER NOT NULL,
    at INTEGER NOT NULL,
    gap TEXT NOT NULL,
    handle TEXT NOT NULL,
    pr INTEGER NOT NULL,
    head TEXT NOT NULL,
    PRIMARY KEY (desk, run_id)
);

CREATE TABLE goldbach_task_openings (
    desk TEXT NOT NULL REFERENCES desks(slug),
    gap TEXT NOT NULL,
    opened_at INTEGER NOT NULL,
    PRIMARY KEY (desk, gap)
);

CREATE TABLE goldbach_resolution_targets (
    desk TEXT NOT NULL REFERENCES desks(slug),
    gap TEXT NOT NULL,
    target TEXT NOT NULL,
    PRIMARY KEY (desk, gap)
);

CREATE TABLE workbench_sessions (
    desk TEXT NOT NULL REFERENCES desks(slug),
    token_hash TEXT NOT NULL,
    instance TEXT NOT NULL,
    last_seen INTEGER NOT NULL,
    PRIMARY KEY (desk, token_hash)
);
CREATE INDEX workbench_seen ON workbench_sessions(desk, last_seen);

CREATE TABLE consumed_recover_challenges (
    desk TEXT NOT NULL REFERENCES desks(slug),
    challenge_hash TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    consumed_at INTEGER NOT NULL,
    PRIMARY KEY (desk, challenge_hash)
);
CREATE INDEX consumed_recover_challenges_expires
    ON consumed_recover_challenges(desk, expires_at);

-- 拆题和组装。已有任务也可以作为前提，child 不强制引用 cut_tasks。
CREATE TABLE desk_reductions (
    desk TEXT NOT NULL REFERENCES desks(slug),
    run INTEGER NOT NULL,
    parent TEXT NOT NULL,
    module TEXT NOT NULL,
    state TEXT NOT NULL,
    reason TEXT,
    PRIMARY KEY (desk, run)
);
CREATE INDEX desk_reductions_by_parent ON desk_reductions(desk, parent, state);

CREATE TABLE cut_tasks (
    desk TEXT NOT NULL REFERENCES desks(slug),
    id TEXT NOT NULL,
    descriptor TEXT NOT NULL,
    PRIMARY KEY (desk, id)
);

CREATE TABLE cut_premises (
    desk TEXT NOT NULL REFERENCES desks(slug),
    run INTEGER NOT NULL,
    position INTEGER NOT NULL,
    child TEXT NOT NULL,
    PRIMARY KEY (desk, run, position),
    UNIQUE (desk, run, child)
);
CREATE INDEX cuts_using_child ON cut_premises(desk, child);

CREATE TABLE assembled_proofs (
    desk TEXT NOT NULL REFERENCES desks(slug),
    gap TEXT NOT NULL,
    run INTEGER NOT NULL,
    certificate TEXT NOT NULL,
    PRIMARY KEY (desk, gap)
);

-- 计分、补充证明与共享奖池
CREATE TABLE point_adjustments (
    desk TEXT NOT NULL REFERENCES desks(slug),
    id INTEGER NOT NULL,
    handle TEXT NOT NULL,
    github_uid INTEGER,
    points INTEGER NOT NULL,
    reason TEXT NOT NULL,
    gap TEXT,
    run_id INTEGER,
    effective_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (desk, id),
    UNIQUE (desk, run_id)
);
CREATE INDEX point_adjustments_handle ON point_adjustments(desk, handle);

CREATE TABLE additional_proofs (
    desk TEXT NOT NULL REFERENCES desks(slug),
    id INTEGER NOT NULL,
    gap TEXT NOT NULL,
    handle TEXT NOT NULL,
    github_uid INTEGER,
    original_run_id INTEGER,
    original_submitted_at INTEGER NOT NULL,
    reverified_at INTEGER NOT NULL,
    source_sha256 TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    file_path TEXT NOT NULL,
    reason TEXT NOT NULL,
    counts_as_proof INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (desk, id),
    UNIQUE (desk, original_run_id)
);
CREATE INDEX additional_proofs_gap ON additional_proofs(desk, gap, original_submitted_at, id);
CREATE INDEX additional_proofs_handle ON additional_proofs(desk, handle);

CREATE TABLE reward_pools (
    desk TEXT NOT NULL REFERENCES desks(slug),
    id INTEGER NOT NULL,
    target TEXT NOT NULL,
    version TEXT NOT NULL,
    opener TEXT,
    points INTEGER,
    opened_at INTEGER,
    closes_at INTEGER,
    finalized_at INTEGER,
    intake_closes_at INTEGER,
    settlement_retry_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (desk, id),
    UNIQUE (desk, target, version),
    CHECK (closes_at = opened_at + 3600)
);
CREATE INDEX pending_pool ON reward_pools(desk, closes_at) WHERE finalized_at IS NULL;

CREATE TABLE reward_shares (
    desk TEXT NOT NULL REFERENCES desks(slug),
    pool_id INTEGER NOT NULL,
    github_uid INTEGER NOT NULL,
    submission TEXT NOT NULL,
    numerator INTEGER NOT NULL CHECK (numerator > 0),
    denominator INTEGER NOT NULL CHECK (denominator > 0),
    PRIMARY KEY (desk, pool_id, github_uid),
    UNIQUE (desk, submission),
    FOREIGN KEY (desk, pool_id) REFERENCES reward_pools(desk, id)
);

CREATE VIEW public_reward_pools AS
    SELECT p.*, l.handle AS opener_handle
    FROM reward_pools AS p
    LEFT JOIN goldbach_leases AS l
      ON l.desk = p.desk AND l.receipt_id = p.opener;

CREATE VIEW posted_reward_shares AS
    SELECT l.*, p.finalized_at AS credited_at, s.numerator, s.denominator,
           (1.0 * s.numerator / s.denominator) AS credit
    FROM reward_shares AS s
    JOIN goldbach_leases AS l
      ON l.desk = s.desk AND l.receipt_id = s.submission
    JOIN reward_pools AS p
      ON p.desk = s.desk AND p.id = s.pool_id
    WHERE p.finalized_at IS NOT NULL;

-- 以下四张为历史兼容表。仅从原本存在这些表的研究桌导入。
CREATE TABLE goldbach_baseline_replays (
    desk TEXT NOT NULL REFERENCES desks(slug),
    run_id INTEGER NOT NULL,
    at INTEGER NOT NULL,
    reason TEXT NOT NULL,
    used_at INTEGER,
    used_run INTEGER,
    PRIMARY KEY (desk, run_id)
);

CREATE TABLE dynamic_routes (
    desk TEXT NOT NULL REFERENCES desks(slug),
    id TEXT NOT NULL,
    descriptor_json TEXT NOT NULL,
    author_uid INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (desk, id)
);

CREATE TABLE dynamic_tasks (
    desk TEXT NOT NULL REFERENCES desks(slug),
    id TEXT NOT NULL,
    module TEXT NOT NULL,
    file TEXT NOT NULL,
    statement TEXT NOT NULL,
    statement_sha256 TEXT NOT NULL,
    descriptor_json TEXT NOT NULL,
    claims_closed INTEGER NOT NULL DEFAULT 0,
    closed_reason TEXT,
    author_uid INTEGER NOT NULL,
    author_handle TEXT NOT NULL,
    lean_checked_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (desk, id),
    UNIQUE (desk, module),
    UNIQUE (desk, file)
);
-- (desk, module) 的唯一约束已覆盖旧的 idx_dynamic_tasks_module 查询。
CREATE INDEX idx_dynamic_tasks_stmt_sha ON dynamic_tasks(desk, statement_sha256);

CREATE TABLE dynamic_task_audit (
    desk TEXT NOT NULL REFERENCES desks(slug),
    seq INTEGER NOT NULL,
    task_id TEXT NOT NULL,
    action TEXT NOT NULL,
    actor_uid INTEGER NOT NULL,
    actor_handle TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (desk, seq)
);
CREATE INDEX idx_dynamic_task_audit_task ON dynamic_task_audit(desk, task_id, seq DESC);
