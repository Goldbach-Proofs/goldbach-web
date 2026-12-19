CREATE TABLE actor_bans (
    actor_key TEXT PRIMARY KEY,
    github_uid INTEGER,
    handle TEXT,
    reason TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER
);

CREATE TABLE actor_hard_flag_permissions (
    identity_key        TEXT PRIMARY KEY,
    handle              TEXT NOT NULL,
    actor_id            INTEGER,
    github_uid          INTEGER,
    can_flag            INTEGER NOT NULL DEFAULT 1 CHECK (can_flag IN (0, 1)),
    revoke_count        INTEGER NOT NULL DEFAULT 0,
    revoked_flag_id     INTEGER REFERENCES task_hard_flags(id) ON DELETE SET NULL,
    revoked_by_handle   TEXT NOT NULL DEFAULT '',
    revoked_reason      TEXT NOT NULL DEFAULT '',
    revoked_at          INTEGER,
    restored_by_handle  TEXT NOT NULL DEFAULT '',
    restored_note       TEXT NOT NULL DEFAULT '',
    restored_at         INTEGER,
    updated_at          INTEGER NOT NULL
);

CREATE TABLE actor_identities (
    github_uid INTEGER PRIMARY KEY,
    handle TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE actor_strikes (
    actor_key TEXT PRIMARY KEY,
    github_uid INTEGER,
    handle TEXT NOT NULL,
    strikes INTEGER NOT NULL DEFAULT 0,
    last_strike_at INTEGER NOT NULL,
    decayed_at INTEGER NOT NULL
);

CREATE TABLE actors (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    handle        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name  TEXT NOT NULL DEFAULT '',
    banned        INTEGER NOT NULL DEFAULT 0,
    ban_reason    TEXT NOT NULL DEFAULT '',
    created_at    INTEGER NOT NULL
);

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

CREATE TABLE afdian_orders (
    out_trade_no TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    plan_id TEXT NOT NULL DEFAULT '',
    month INTEGER NOT NULL DEFAULT 0,
    total_cents INTEGER NOT NULL,
    show_cents INTEGER NOT NULL DEFAULT 0,
    status INTEGER NOT NULL,
    remark TEXT NOT NULL DEFAULT '',
    custom_order_id TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 0,
    first_seen_at INTEGER NOT NULL,
    source TEXT NOT NULL DEFAULT ''
);

CREATE TABLE afdian_sponsors (
    user_id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    first_pay_at INTEGER,
    last_pay_at INTEGER
);

CREATE TABLE afdian_sync (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE api_tokens (
    id            TEXT PRIMARY KEY,
    actor_id      INTEGER NOT NULL REFERENCES actors(id),
    token_hash    TEXT NOT NULL UNIQUE,
    scopes        TEXT NOT NULL,
    label         TEXT NOT NULL DEFAULT '',
    created_at    INTEGER NOT NULL,
    expires_at    INTEGER,
    revoked_at    INTEGER,
    last_used_at  INTEGER
);

CREATE TABLE assembled_proofs (
    desk TEXT NOT NULL REFERENCES desks(slug),
    gap TEXT NOT NULL,
    run INTEGER NOT NULL,
    certificate TEXT NOT NULL,
    PRIMARY KEY (desk, gap)
);

CREATE TABLE audit_log (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    action        TEXT NOT NULL,
    actor_handle  TEXT NOT NULL,
    target        TEXT NOT NULL,
    detail_json   TEXT NOT NULL DEFAULT '{}',
    created_at    INTEGER NOT NULL
);

CREATE TABLE ci_v4_events (
    event_id    TEXT PRIMARY KEY,
    job_id      TEXT NOT NULL,
    event_type  TEXT NOT NULL,
    received_at INTEGER NOT NULL
);

CREATE TABLE community_work_audit (
    work_id INTEGER NOT NULL,
    version INTEGER NOT NULL,
    actor_uid TEXT NOT NULL,
    action TEXT NOT NULL,
    before_status TEXT,
    after_status TEXT NOT NULL,
    occurred_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (work_id, version)
);

CREATE TABLE community_works (
    id INTEGER PRIMARY KEY,
    owner_uid TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    purpose TEXT NOT NULL,
    url TEXT NOT NULL,
    author TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','approved','rejected','withdrawn')),
    version INTEGER NOT NULL CHECK (version > 0)
);

CREATE TABLE consumed_recover_challenges (
    desk TEXT NOT NULL REFERENCES desks(slug),
    challenge_hash TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    consumed_at INTEGER NOT NULL,
    PRIMARY KEY (desk, challenge_hash)
);

CREATE TABLE core_outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
    created_at INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    next_retry_at INTEGER NOT NULL DEFAULT 0,
    processed_at INTEGER,
    last_error TEXT
);

CREATE TABLE cut_premises (
    desk TEXT NOT NULL REFERENCES desks(slug),
    run INTEGER NOT NULL,
    position INTEGER NOT NULL,
    child TEXT NOT NULL,
    PRIMARY KEY (desk, run, position),
    UNIQUE (desk, run, child)
);

CREATE TABLE cut_tasks (
    desk TEXT NOT NULL REFERENCES desks(slug),
    id TEXT NOT NULL,
    descriptor TEXT NOT NULL,
    PRIMARY KEY (desk, id)
);

CREATE TABLE desk_profiles (
    slug TEXT PRIMARY KEY REFERENCES desks(slug) ON DELETE CASCADE,
    question_zh TEXT NOT NULL DEFAULT '',
    question_en TEXT NOT NULL DEFAULT '',
    formula TEXT NOT NULL DEFAULT '',
    summary_zh TEXT NOT NULL DEFAULT '',
    summary_en TEXT NOT NULL DEFAULT '',
    background_zh TEXT NOT NULL DEFAULT '',
    background_en TEXT NOT NULL DEFAULT '',
    materials_json TEXT NOT NULL DEFAULT '[]',
    origin TEXT NOT NULL DEFAULT 'dynamic',
    created_by TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE desk_reductions (
    desk TEXT NOT NULL REFERENCES desks(slug),
    run INTEGER NOT NULL,
    parent TEXT NOT NULL,
    module TEXT NOT NULL,
    state TEXT NOT NULL,
    reason TEXT,
    PRIMARY KEY (desk, run)
);

CREATE TABLE desk_sequences (
    desk TEXT NOT NULL REFERENCES desks(slug),
    entity TEXT NOT NULL CHECK (entity IN
        ('goldbach_leases', 'point_adjustments', 'additional_proofs', 'dynamic_task_audit', 'reward_pools')),
    last_id INTEGER NOT NULL CHECK (typeof(last_id) = 'integer' AND last_id >= 0),
    PRIMARY KEY (desk, entity)
);

CREATE TABLE desks (
    slug            TEXT PRIMARY KEY,
    title_zh        TEXT NOT NULL,
    title_en        TEXT NOT NULL,
    description_zh  TEXT NOT NULL DEFAULT '',
    description_en  TEXT NOT NULL DEFAULT '',
    created_at      INTEGER NOT NULL
, visibility TEXT NOT NULL DEFAULT 'public', updated_at INTEGER NOT NULL DEFAULT 0);

CREATE TABLE device_requests (
    ticket TEXT PRIMARY KEY,
    purpose TEXT NOT NULL,
    handle TEXT,
    device_code TEXT NOT NULL,
    user_code TEXT NOT NULL,
    expires INTEGER NOT NULL,
    interval INTEGER NOT NULL,
    next_poll INTEGER NOT NULL
);

CREATE TABLE device_starts (
    network TEXT NOT NULL,
    started INTEGER NOT NULL
);

CREATE TABLE dynamic_routes (
    desk TEXT NOT NULL REFERENCES desks(slug),
    id TEXT NOT NULL,
    descriptor_json TEXT NOT NULL,
    author_uid INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (desk, id)
);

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

CREATE TABLE goldbach_baseline_replays (
    desk TEXT NOT NULL REFERENCES desks(slug),
    run_id INTEGER NOT NULL,
    at INTEGER NOT NULL,
    reason TEXT NOT NULL,
    used_at INTEGER,
    used_run INTEGER,
    PRIMARY KEY (desk, run_id)
);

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
    direct_submission INTEGER NOT NULL DEFAULT 0, task_rev INTEGER CHECK(task_rev>=1),
    PRIMARY KEY (desk, token_hash),
    UNIQUE (desk, lease_seq),
    UNIQUE (desk, run_id)
);

CREATE TABLE goldbach_resolution_targets (
    desk TEXT NOT NULL REFERENCES desks(slug),
    gap TEXT NOT NULL,
    target TEXT NOT NULL,
    PRIMARY KEY (desk, gap)
);

CREATE TABLE goldbach_task_openings (
    desk TEXT NOT NULL REFERENCES desks(slug),
    gap TEXT NOT NULL,
    opened_at INTEGER NOT NULL,
    PRIMARY KEY (desk, gap)
);

CREATE TABLE jobs (
    id               TEXT PRIMARY KEY,
    kind             TEXT NOT NULL, -- verify | check_statement | assembly
    desk             TEXT NOT NULL,
    target_id        TEXT NOT NULL, -- submission_id | draft_id | reduction_id
    owner_actor_id   INTEGER,
    capability       TEXT NOT NULL DEFAULT 'standard', -- standard | grh | statement
    payload_json     TEXT NOT NULL,
    state            TEXT NOT NULL DEFAULT 'queued', -- queued | running | completed | failed | cancelled
    worker_id        TEXT,
    worker_actor_id  INTEGER,
    lease_token      TEXT,
    lease_expires_at INTEGER,
    attempts         INTEGER NOT NULL DEFAULT 0,
    max_attempts     INTEGER NOT NULL DEFAULT 3,
    stage            TEXT NOT NULL DEFAULT 'queued',
    result_json      TEXT,
    created_at       INTEGER NOT NULL,
    started_at       INTEGER,
    finished_at      INTEGER
, ci_backend TEXT NOT NULL DEFAULT 'v3', ci_v4_dispatched_at INTEGER, ci_v4_attempts INTEGER NOT NULL DEFAULT 0, ci_v4_next_retry_at INTEGER NOT NULL DEFAULT 0, ci_v4_last_error TEXT NOT NULL DEFAULT '', ci_v4_subresults_json TEXT);

CREATE TABLE lifecycle_cut_tasks(
        desk TEXT NOT NULL, id TEXT NOT NULL, statement_sha256 TEXT NOT NULL, status TEXT NOT NULL,
        closed_reason TEXT NOT NULL DEFAULT '', updated_at INTEGER NOT NULL DEFAULT 0,
        task_rev INTEGER NOT NULL DEFAULT 1, closing_event TEXT, PRIMARY KEY(desk,id));

CREATE TABLE lifecycle_workspace(protocol TEXT PRIMARY KEY, workspace_id TEXT NOT NULL);

CREATE TABLE links (
    subject TEXT PRIMARY KEY,
    github_id INTEGER UNIQUE NOT NULL,
    handle TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    avatar_url TEXT NOT NULL,
    profile_url TEXT NOT NULL
);

CREATE TABLE logo_publication_imports (
    name TEXT PRIMARY KEY
);

CREATE TABLE logo_publications (
    logo_id INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    phase TEXT NOT NULL,
    retry_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (logo_id, revision)
);

CREATE TABLE mirrored_cdn_logos (
    logo_id INTEGER PRIMARY KEY,
    revision INTEGER NOT NULL
);

CREATE TABLE moderation_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at INTEGER NOT NULL,
    desk TEXT NOT NULL,
    kind TEXT NOT NULL,
    github_uid INTEGER,
    handle TEXT NOT NULL,
    run_id INTEGER,
    gap TEXT,
    head TEXT,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE TABLE pending_task_drafts (
    job_id       TEXT PRIMARY KEY REFERENCES jobs(id),
    desk         TEXT NOT NULL,
    actor_id     INTEGER NOT NULL,
    handle       TEXT NOT NULL,
    tasks_json   TEXT NOT NULL,
    routes_json  TEXT NOT NULL DEFAULT '[]',
    created_at   INTEGER NOT NULL
);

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

CREATE TABLE reduction_premises (
    reduction_id   TEXT NOT NULL REFERENCES reductions(id),
    position       INTEGER NOT NULL,
    child_task_id  TEXT NOT NULL REFERENCES tasks(id),
    PRIMARY KEY (reduction_id, position)
);

CREATE TABLE reductions (
    id                      TEXT PRIMARY KEY,
    desk                    TEXT NOT NULL,
    parent_id               TEXT NOT NULL REFERENCES tasks(id),
    submission_id           TEXT NOT NULL,
    module                  TEXT NOT NULL UNIQUE,
    file                    TEXT NOT NULL UNIQUE,
    decl_name               TEXT NOT NULL DEFAULT '',
    state                   TEXT NOT NULL DEFAULT 'live', -- live | completed | superseded | refuted
    assembled_submission_id TEXT,
    created_at              INTEGER NOT NULL,
    completed_at            INTEGER
);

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

CREATE TABLE routes (
    desk            TEXT NOT NULL REFERENCES desks(slug),
    id              TEXT NOT NULL,
    title_zh        TEXT NOT NULL,
    title_en        TEXT NOT NULL,
    description_zh  TEXT NOT NULL DEFAULT '',
    description_en  TEXT NOT NULL DEFAULT '',
    feeds_json      TEXT NOT NULL DEFAULT '[]',
    created_at      INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'approved', requested_by TEXT NOT NULL DEFAULT 'system', reviewed_by TEXT NOT NULL DEFAULT '', reviewed_at INTEGER, review_note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (desk, id)
);

CREATE TABLE sessions (
    sid TEXT PRIMARY KEY,
    csrf TEXT NOT NULL,
    lang TEXT NOT NULL,
    expires INTEGER NOT NULL,
    state TEXT,
    subject TEXT,
    profile TEXT,
    handle TEXT,
    challenge TEXT,
    device_ticket TEXT,
    device_code TEXT
);

CREATE TABLE site_admins (
    subject TEXT PRIMARY KEY,
    slot TEXT UNIQUE
);

CREATE TABLE sponsor_logos (
    id INTEGER PRIMARY KEY,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    png BLOB,
    state TEXT NOT NULL DEFAULT 'pending',
    submitted INTEGER NOT NULL,
    reviewer TEXT,
    reviewed INTEGER,
    website TEXT NOT NULL DEFAULT '',
    display_position INTEGER,
    owner_name TEXT NOT NULL DEFAULT '',
    owner_url TEXT NOT NULL DEFAULT '',
    owner_avatar TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'participant',
    revision INTEGER NOT NULL DEFAULT 0,
    participant_duplicate INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE submissions (
    id               TEXT PRIMARY KEY,
    desk             TEXT NOT NULL,
    task_id          TEXT NOT NULL REFERENCES tasks(id),
    kind             TEXT NOT NULL, -- prove | refute | cut
    module           TEXT NOT NULL,
    entry_file       TEXT NOT NULL,
    actor_id         INTEGER NOT NULL REFERENCES actors(id),
    handle           TEXT NOT NULL,
    model            TEXT NOT NULL DEFAULT '',
    harness          TEXT NOT NULL DEFAULT '',
    harness_version  TEXT NOT NULL DEFAULT '',
    bundle_sha256    TEXT NOT NULL,
    file_count       INTEGER NOT NULL,
    total_bytes      INTEGER NOT NULL,
    files_json       TEXT NOT NULL,
    uses_grh         INTEGER NOT NULL DEFAULT 0,
    state            TEXT NOT NULL DEFAULT 'queued', -- queued | running | accepted | rejected | error | cancelled | superseded
    manifest_json    TEXT,
    diagnostic       TEXT NOT NULL DEFAULT '',
    points_awarded   INTEGER NOT NULL DEFAULT 0,
    elapsed_ms       INTEGER NOT NULL DEFAULT 0,
    created_at       INTEGER NOT NULL,
    started_at       INTEGER,
    finished_at      INTEGER
);

CREATE TABLE task_hard_flags (
    id                  INTEGER PRIMARY KEY,
    task_id             TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    desk                TEXT NOT NULL REFERENCES desks(slug),
    status              TEXT NOT NULL CHECK (status IN ('pending_review', 'approved', 'rejected', 'superseded_solved', 'revoked')),
    reason_short        TEXT NOT NULL,
    evidence            TEXT NOT NULL DEFAULT '',
    flagger_identity    TEXT NOT NULL,
    flagger_actor_id    INTEGER,
    flagger_handle      TEXT NOT NULL,
    flagger_github_uid  INTEGER,
    model               TEXT NOT NULL,
    harness             TEXT NOT NULL DEFAULT '',
    source_channel      TEXT NOT NULL DEFAULT 'api',
    created_at          INTEGER NOT NULL,
    reviewed_by_actor   INTEGER,
    reviewed_by_handle  TEXT NOT NULL DEFAULT '',
    review_note         TEXT NOT NULL DEFAULT '',
    reviewed_at         INTEGER,
    points_awarded      INTEGER NOT NULL DEFAULT 0,
    point_adjustment_id INTEGER,
    points_awarded_at   INTEGER
);

CREATE TABLE tasks (
    id                      TEXT PRIMARY KEY,
    desk                    TEXT NOT NULL REFERENCES desks(slug),
    route_id                TEXT NOT NULL DEFAULT 'default',
    module                  TEXT NOT NULL UNIQUE COLLATE NOCASE,
    file                    TEXT NOT NULL UNIQUE COLLATE NOCASE,
    statement               TEXT NOT NULL,
    statement_sha256        TEXT NOT NULL,
    origin                  TEXT NOT NULL DEFAULT 'dynamic', -- seed | dynamic | cut
    parent_id               TEXT,
    depth                   INTEGER NOT NULL DEFAULT 0,
    status                  TEXT NOT NULL DEFAULT 'open',    -- open | proved | refuted | closed
    closed_reason           TEXT NOT NULL DEFAULT '',
    points_base             INTEGER NOT NULL DEFAULT 1,
    opened_at               INTEGER NOT NULL,
    depends_on_json         TEXT NOT NULL DEFAULT '[]',
    imports_json            TEXT NOT NULL DEFAULT '[]',
    metadata_json           TEXT NOT NULL DEFAULT '{}',
    author_handle           TEXT NOT NULL DEFAULT 'system',
    lean_checked_at         INTEGER,
    resolved_module         TEXT,
    resolved_sha256         TEXT,
    resolved_decl           TEXT,
    canonical_submission_id TEXT,
    created_at              INTEGER NOT NULL,
    updated_at              INTEGER NOT NULL
, visibility TEXT NOT NULL DEFAULT 'public', task_rev INTEGER NOT NULL DEFAULT 1 CHECK(task_rev>=1), closing_event TEXT);

CREATE TABLE verdicts (
    desk TEXT NOT NULL REFERENCES desks(slug),
    run_id INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    body BLOB,
    PRIMARY KEY (desk, run_id, attempt)
);

CREATE TABLE verified_proofs (
    module         TEXT PRIMARY KEY,
    desk           TEXT NOT NULL,
    task_id        TEXT NOT NULL,
    submission_id  TEXT NOT NULL,
    entry_file     TEXT NOT NULL,
    entry_sha256   TEXT NOT NULL,
    decl_name      TEXT NOT NULL DEFAULT '',
    files_json     TEXT NOT NULL,
    manifest_json  TEXT NOT NULL DEFAULT '{}',
    verified_at    INTEGER NOT NULL
, archived_commit_sha TEXT, archived_pr_url TEXT, archived_at INTEGER, ci_backend TEXT NOT NULL DEFAULT 'v3');
CREATE INDEX IF NOT EXISTS idx_verified_proofs_archived
    ON verified_proofs(archived_at, task_id) WHERE archived_at IS NOT NULL;

CREATE TABLE workbench_sessions (
    desk TEXT NOT NULL REFERENCES desks(slug),
    token_hash TEXT NOT NULL,
    instance TEXT NOT NULL,
    last_seen INTEGER NOT NULL,
    PRIMARY KEY (desk, token_hash)
);

CREATE TABLE workers (
    worker_id          TEXT PRIMARY KEY,
    actor_id           INTEGER NOT NULL,
    capabilities_json  TEXT NOT NULL DEFAULT '[]',
    slots_total        INTEGER NOT NULL DEFAULT 1,
    slots_busy         INTEGER NOT NULL DEFAULT 0,
    cpu_count          INTEGER NOT NULL DEFAULT 0,
    mem_free_mb        INTEGER NOT NULL DEFAULT 0,
    base_revision      TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL DEFAULT 'online',
    last_seen_at       INTEGER NOT NULL,
    meta_json          TEXT NOT NULL DEFAULT '{}'
);

CREATE VIEW lifecycle_tasks AS
        SELECT t.desk,t.id,t.statement_sha256,
               CASE WHEN (d.visibility!='public' OR t.visibility!='public') AND t.closing_event IS NULL
                    THEN 'closed' ELSE t.status END AS status,
               t.task_rev,t.closing_event,'platform' AS source
        FROM tasks t JOIN desks d ON d.slug=t.desk
        UNION ALL
        SELECT c.desk,c.id,c.statement_sha256,
               CASE WHEN d.visibility!='public' AND c.closing_event IS NULL
                    THEN 'closed' ELSE c.status END,
               c.task_rev,c.closing_event,'cut'
        FROM lifecycle_cut_tasks c JOIN desks d ON d.slug=c.desk
        WHERE NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id=c.id);

CREATE VIEW posted_reward_shares AS
    SELECT l.*, p.finalized_at AS credited_at, s.numerator, s.denominator,
           (1.0 * s.numerator / s.denominator) AS credit
    FROM reward_shares AS s
    JOIN goldbach_leases AS l
      ON l.desk = s.desk AND l.receipt_id = s.submission
    JOIN reward_pools AS p
      ON p.desk = s.desk AND p.id = s.pool_id
    WHERE p.finalized_at IS NOT NULL;

CREATE VIEW public_reward_pools AS
    SELECT p.*, l.handle AS opener_handle
    FROM reward_pools AS p
    LEFT JOIN goldbach_leases AS l
      ON l.desk = p.desk AND l.receipt_id = p.opener;

CREATE INDEX accepted_lemma
    ON verdicts(desk, json_extract(CAST(body AS TEXT), '$.lemma_id'), run_id, attempt)
    WHERE json_extract(CAST(body AS TEXT), '$.verdict') = 'ACCEPTED';

CREATE INDEX accepted_proved_lemma
    ON verdicts(desk, json_extract(CAST(body AS TEXT), '$.lemma_id'))
    WHERE json_extract(CAST(body AS TEXT), '$.verdict') = 'ACCEPTED'
    AND COALESCE(json_extract(CAST(body AS TEXT), '$.kind'), 'prove') = 'prove';

CREATE INDEX actor_identities_handle ON actor_identities(handle);

CREATE INDEX additional_proofs_gap ON additional_proofs(desk, gap, original_submitted_at, id);

CREATE INDEX additional_proofs_handle ON additional_proofs(desk, handle);

CREATE INDEX afdian_orders_created ON afdian_orders(created_at);

CREATE INDEX afdian_orders_user ON afdian_orders(user_id, status);

CREATE INDEX community_works_owner ON community_works(owner_uid, id);

CREATE INDEX community_works_status ON community_works(status, id);

CREATE INDEX consumed_recover_challenges_expires
    ON consumed_recover_challenges(desk, expires_at);

CREATE INDEX core_outbox_pending ON core_outbox(next_retry_at,seq) WHERE processed_at IS NULL;

CREATE INDEX cuts_using_child ON cut_premises(desk, child);

CREATE INDEX desk_reductions_by_parent ON desk_reductions(desk, parent, state);

CREATE INDEX expiry ON sessions(expires);

CREATE INDEX goldbach_leases_accepted ON goldbach_leases(desk, verdict, kind, finished_at)
    WHERE verdict = 'ACCEPTED' AND run_id IS NOT NULL;

CREATE INDEX goldbach_leases_active ON goldbach_leases(desk, expires_at, gap, submitted_at, run_id)
    WHERE released_at IS NULL AND finished_at IS NULL;

CREATE UNIQUE INDEX goldbach_leases_authorized_head
    ON goldbach_leases(desk, pr, head) WHERE run_id IS NOT NULL;

CREATE INDEX goldbach_leases_gap ON goldbach_leases(desk, gap);

CREATE INDEX goldbach_leases_gap_open
    ON goldbach_leases(desk, gap, expires_at, submitted_at, reward_pool_id, received_at)
    WHERE released_at IS NULL AND finished_at IS NULL;

CREATE INDEX goldbach_leases_ip_time ON goldbach_leases(desk, ip_key, claimed_at);

CREATE INDEX goldbach_leases_refutations ON goldbach_leases(desk, run_id DESC)
    WHERE kind = 'refute' AND verdict = 'ACCEPTED';

CREATE INDEX idx_actor_hard_flag_perm_handle
    ON actor_hard_flag_permissions(handle COLLATE NOCASE);

CREATE INDEX idx_dynamic_task_audit_task ON dynamic_task_audit(desk, task_id, seq DESC);

CREATE INDEX idx_dynamic_tasks_stmt_sha ON dynamic_tasks(desk, statement_sha256);

CREATE INDEX idx_jobs_backend ON jobs(ci_backend, state, created_at);

CREATE INDEX idx_jobs_desk_sub ON jobs(json_extract(payload_json, '$.desk_submission_id'));

CREATE INDEX idx_jobs_queue ON jobs(state, capability, created_at);

CREATE INDEX idx_jobs_target ON jobs(target_id, kind);

CREATE INDEX idx_reductions_parent ON reductions(parent_id, state);

CREATE INDEX idx_submissions_actor ON submissions(actor_id, created_at DESC);

CREATE INDEX idx_submissions_task ON submissions(task_id, state);

CREATE INDEX idx_task_hard_flags_desk_status
    ON task_hard_flags(desk, status, created_at DESC);

CREATE INDEX idx_task_hard_flags_flagger_status
    ON task_hard_flags(flagger_identity, status);

CREATE INDEX idx_tasks_desk_status ON tasks(desk, status);

CREATE INDEX idx_tasks_stmt_sha ON tasks(statement_sha256);

CREATE INDEX idx_tasks_visibility ON tasks(visibility, desk, status);

CREATE INDEX lease_gap_proof ON goldbach_leases(desk, gap, statement_sha256, kind) WHERE pr > 0;

CREATE INDEX lease_pr_head ON goldbach_leases(desk, pr, head);

CREATE INDEX lease_target_module ON goldbach_leases(desk, target_module);

CREATE INDEX moderation_events_actor ON moderation_events(github_uid, handle, created_at DESC);

CREATE INDEX moderation_events_created ON moderation_events(created_at DESC);

CREATE UNIQUE INDEX one_participant_per_owner
    ON sponsor_logos(owner)
    WHERE kind='participant'
      AND participant_duplicate=0;

CREATE INDEX pending_pool ON reward_pools(desk, closes_at) WHERE finalized_at IS NULL;

CREATE INDEX point_adjustments_handle ON point_adjustments(desk, handle);

CREATE INDEX pool_submissions ON goldbach_leases(desk, reward_pool_id, received_at);

CREATE UNIQUE INDEX shared_receipt
    ON goldbach_leases(desk, receipt_id) WHERE receipt_id IS NOT NULL;

CREATE INDEX sponsor_kind ON sponsor_logos(kind,state,id);

CREATE INDEX sponsor_owner ON sponsor_logos(owner,submitted);

CREATE INDEX sponsor_state ON sponsor_logos(state,id);

CREATE UNIQUE INDEX uq_task_hard_flags_active
    ON task_hard_flags(task_id)
    WHERE status IN ('pending_review', 'approved');

CREATE INDEX workbench_seen ON workbench_sessions(desk, last_seen);

CREATE TRIGGER guard_formal_claim BEFORE INSERT ON goldbach_leases BEGIN
        SELECT CASE WHEN NOT EXISTS (
          SELECT 1 FROM lifecycle_tasks t JOIN goldbach_task_openings o ON o.desk=t.desk AND o.gap=t.id
          WHERE t.desk=NEW.desk AND t.id=NEW.gap AND t.status='open' AND t.closing_event IS NULL
            AND t.task_rev=NEW.task_rev AND t.statement_sha256=NEW.statement_sha256
            AND t.statement_sha256<>''
            AND (NOT EXISTS (SELECT 1 FROM cut_tasks c WHERE c.desk=t.desk AND c.id=t.id)
              OR EXISTS (SELECT 1 FROM cut_premises p JOIN desk_reductions r USING(desk,run)
                         WHERE p.desk=t.desk AND p.child=t.id AND r.state='live'))
        ) THEN RAISE(ABORT,'stale or unbound formal lease') END;
     END;

CREATE TRIGGER guard_formal_identity BEFORE UPDATE OF desk,gap,task_rev,statement_sha256
        ON goldbach_leases WHEN OLD.desk IS NOT NEW.desk OR OLD.gap IS NOT NEW.gap
         OR OLD.task_rev IS NOT NEW.task_rev OR OLD.statement_sha256 IS NOT NEW.statement_sha256
        BEGIN SELECT RAISE(ABORT,'formal lease binding is immutable'); END;

CREATE TRIGGER guard_formal_submit BEFORE UPDATE OF submitted_at,pr,head,direct_submission
        ON goldbach_leases WHEN OLD.submitted_at IS NULL AND (NEW.submitted_at IS NOT NULL OR
        (OLD.pr IS NULL AND NEW.pr IS NOT NULL) OR (OLD.head IS NULL AND NEW.head IS NOT NULL)
        OR (OLD.direct_submission=0 AND NEW.direct_submission<>0)) BEGIN
        SELECT CASE WHEN OLD.released_at IS NOT NULL OR OLD.finished_at IS NOT NULL
                    THEN RAISE(ABORT,'inactive formal lease') END;

        SELECT CASE WHEN NOT EXISTS (
          SELECT 1 FROM lifecycle_tasks t JOIN goldbach_task_openings o ON o.desk=t.desk AND o.gap=t.id
          WHERE t.desk=NEW.desk AND t.id=NEW.gap AND t.status='open' AND t.closing_event IS NULL
            AND t.task_rev=NEW.task_rev AND t.statement_sha256=NEW.statement_sha256
            AND t.statement_sha256<>''
            AND (NOT EXISTS (SELECT 1 FROM cut_tasks c WHERE c.desk=t.desk AND c.id=t.id)
              OR EXISTS (SELECT 1 FROM cut_premises p JOIN desk_reductions r USING(desk,run)
                         WHERE p.desk=t.desk AND p.child=t.id AND r.state='live'))
        ) THEN RAISE(ABORT,'stale or unbound formal lease') END;
     END;
