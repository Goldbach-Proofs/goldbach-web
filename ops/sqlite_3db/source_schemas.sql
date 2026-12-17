-- 21 或 23 个离线源库的无数据 DDL 白名单，按来源分组，不能整文件执行。
-- 2026-12-08 结构和 dev ef4200b 的找回票据。此处不包含目标辅助表。

-- [points]
CREATE TABLE IF NOT EXISTS point_redemptions (
    desk TEXT NOT NULL,
    github_uid BIGINT NOT NULL CHECK (github_uid > 0),
    kind TEXT NOT NULL,
    target TEXT NOT NULL,
    cost BIGINT NOT NULL CHECK (cost > 0),
    created_at BIGINT NOT NULL,
    PRIMARY KEY (desk, kind, target)
);
CREATE INDEX IF NOT EXISTS point_redemptions_uid ON point_redemptions (github_uid);
CREATE TABLE IF NOT EXISTS point_claim_priority (
    desk TEXT NOT NULL,
    gap TEXT NOT NULL,
    statement_sha256 TEXT NOT NULL,
    github_uid BIGINT NOT NULL CHECK (github_uid > 0),
    queued_at BIGINT NOT NULL,
    PRIMARY KEY (desk, gap, statement_sha256, github_uid)
);

-- [platform]
CREATE TABLE actors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handle TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL DEFAULT '',
    banned INTEGER NOT NULL DEFAULT 0,
    ban_reason TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE TABLE api_tokens (
    id TEXT PRIMARY KEY,
    actor_id INTEGER NOT NULL REFERENCES actors(id),
    token_hash TEXT NOT NULL UNIQUE,
    scopes TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    expires_at INTEGER,
    revoked_at INTEGER,
    last_used_at INTEGER
);
CREATE TABLE audit_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    action TEXT NOT NULL,
    actor_handle TEXT NOT NULL,
    target TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL
);
CREATE TABLE ci_v4_events (
    event_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    received_at INTEGER NOT NULL
);
CREATE TABLE desks (
    slug TEXT PRIMARY KEY,
    title_zh TEXT NOT NULL,
    title_en TEXT NOT NULL,
    description_zh TEXT NOT NULL DEFAULT '',
    description_en TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'public',
    updated_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    desk TEXT NOT NULL,
    target_id TEXT NOT NULL,
    owner_actor_id INTEGER,
    capability TEXT NOT NULL DEFAULT 'standard',
    payload_json TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued',
    worker_id TEXT,
    worker_actor_id INTEGER,
    lease_token TEXT,
    lease_expires_at INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    stage TEXT NOT NULL DEFAULT 'queued',
    result_json TEXT,
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    finished_at INTEGER,
    ci_backend TEXT NOT NULL DEFAULT 'v3',
    ci_v4_dispatched_at INTEGER,
    ci_v4_attempts INTEGER NOT NULL DEFAULT 0,
    ci_v4_next_retry_at INTEGER NOT NULL DEFAULT 0,
    ci_v4_last_error TEXT NOT NULL DEFAULT '',
    ci_v4_subresults_json TEXT
);
CREATE TABLE pending_task_drafts (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id),
    desk TEXT NOT NULL,
    actor_id INTEGER NOT NULL,
    handle TEXT NOT NULL,
    tasks_json TEXT NOT NULL,
    routes_json TEXT NOT NULL DEFAULT '[]',
    created_at INTEGER NOT NULL
);
CREATE TABLE reduction_premises (
    reduction_id TEXT NOT NULL REFERENCES reductions(id),
    position INTEGER NOT NULL,
    child_task_id TEXT NOT NULL REFERENCES tasks(id),
    PRIMARY KEY (reduction_id, position)
);
CREATE TABLE reductions (
    id TEXT PRIMARY KEY,
    desk TEXT NOT NULL,
    parent_id TEXT NOT NULL REFERENCES tasks(id),
    submission_id TEXT NOT NULL,
    module TEXT NOT NULL UNIQUE,
    file TEXT NOT NULL UNIQUE,
    decl_name TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'live',
    assembled_submission_id TEXT,
    created_at INTEGER NOT NULL,
    completed_at INTEGER
);
CREATE TABLE routes (
    desk TEXT NOT NULL REFERENCES desks(slug),
    id TEXT NOT NULL,
    title_zh TEXT NOT NULL,
    title_en TEXT NOT NULL,
    description_zh TEXT NOT NULL DEFAULT '',
    description_en TEXT NOT NULL DEFAULT '',
    feeds_json TEXT NOT NULL DEFAULT '[]',
    created_at INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'approved',
    requested_by TEXT NOT NULL DEFAULT 'system',
    reviewed_by TEXT NOT NULL DEFAULT '',
    reviewed_at INTEGER,
    review_note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (desk, id)
);
CREATE TABLE submissions (
    id TEXT PRIMARY KEY,
    desk TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    kind TEXT NOT NULL,
    module TEXT NOT NULL,
    entry_file TEXT NOT NULL,
    actor_id INTEGER NOT NULL REFERENCES actors(id),
    handle TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    harness TEXT NOT NULL DEFAULT '',
    harness_version TEXT NOT NULL DEFAULT '',
    bundle_sha256 TEXT NOT NULL,
    file_count INTEGER NOT NULL,
    total_bytes INTEGER NOT NULL,
    files_json TEXT NOT NULL,
    uses_grh INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'queued',
    manifest_json TEXT,
    diagnostic TEXT NOT NULL DEFAULT '',
    points_awarded INTEGER NOT NULL DEFAULT 0,
    elapsed_ms INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    finished_at INTEGER
);
CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    desk TEXT NOT NULL REFERENCES desks(slug),
    route_id TEXT NOT NULL DEFAULT 'default',
    module TEXT NOT NULL UNIQUE COLLATE NOCASE,
    file TEXT NOT NULL UNIQUE COLLATE NOCASE,
    statement TEXT NOT NULL,
    statement_sha256 TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'dynamic',
    parent_id TEXT,
    depth INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open',
    closed_reason TEXT NOT NULL DEFAULT '',
    points_base INTEGER NOT NULL DEFAULT 1,
    opened_at INTEGER NOT NULL,
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    imports_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    author_handle TEXT NOT NULL DEFAULT 'system',
    lean_checked_at INTEGER,
    resolved_module TEXT,
    resolved_sha256 TEXT,
    resolved_decl TEXT,
    canonical_submission_id TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'public'
);
CREATE TABLE verified_proofs (
    module TEXT PRIMARY KEY,
    desk TEXT NOT NULL,
    task_id TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    entry_file TEXT NOT NULL,
    entry_sha256 TEXT NOT NULL,
    decl_name TEXT NOT NULL DEFAULT '',
    files_json TEXT NOT NULL,
    manifest_json TEXT NOT NULL DEFAULT '{}',
    verified_at INTEGER NOT NULL,
    archived_commit_sha TEXT,
    archived_pr_url TEXT,
    archived_at INTEGER,
    ci_backend TEXT NOT NULL DEFAULT 'v3'
);
CREATE TABLE workers (
    worker_id TEXT PRIMARY KEY,
    actor_id INTEGER NOT NULL,
    capabilities_json TEXT NOT NULL DEFAULT '[]',
    slots_total INTEGER NOT NULL DEFAULT 1,
    slots_busy INTEGER NOT NULL DEFAULT 0,
    cpu_count INTEGER NOT NULL DEFAULT 0,
    mem_free_mb INTEGER NOT NULL DEFAULT 0,
    base_revision TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'online',
    last_seen_at INTEGER NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX idx_jobs_backend ON jobs(ci_backend, state, created_at);
CREATE INDEX idx_jobs_desk_sub ON jobs(json_extract(payload_json, '$.desk_submission_id'));
CREATE INDEX idx_jobs_queue ON jobs(state, capability, created_at);
CREATE INDEX idx_jobs_target ON jobs(target_id, kind);
CREATE INDEX idx_reductions_parent ON reductions(parent_id, state);
CREATE INDEX idx_submissions_actor ON submissions(actor_id, created_at DESC);
CREATE INDEX idx_submissions_task ON submissions(task_id, state);
CREATE INDEX idx_tasks_desk_status ON tasks(desk, status);
CREATE INDEX idx_tasks_stmt_sha ON tasks(statement_sha256);
CREATE INDEX idx_tasks_visibility ON tasks(visibility, desk, status);

-- [actor-moderation]
CREATE TABLE actor_bans (
    actor_key TEXT PRIMARY KEY,
    github_uid INTEGER,
    handle TEXT,
    reason TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER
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
CREATE INDEX actor_identities_handle ON actor_identities(handle);
CREATE INDEX moderation_events_actor ON moderation_events(github_uid, handle, created_at DESC);
CREATE INDEX moderation_events_created ON moderation_events(created_at DESC);

-- [github-device]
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

-- [contributor-links]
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
CREATE INDEX afdian_orders_created ON afdian_orders(created_at);
CREATE INDEX afdian_orders_user ON afdian_orders(user_id, status);
CREATE INDEX community_works_owner ON community_works(owner_uid, id);
CREATE INDEX community_works_status ON community_works(status, id);
CREATE INDEX expiry ON sessions(expires);
CREATE UNIQUE INDEX one_participant_per_owner
    ON sponsor_logos(owner)
    WHERE kind='participant'
      AND participant_duplicate=0;
CREATE INDEX sponsor_kind ON sponsor_logos(kind,state,id);
CREATE INDEX sponsor_owner ON sponsor_logos(owner,submitted);
CREATE INDEX sponsor_state ON sponsor_logos(state,id);

-- [mirrored-logos]
CREATE TABLE mirrored_cdn_logos (
    logo_id INTEGER PRIMARY KEY,
    revision INTEGER NOT NULL
);

-- [desk-profiles]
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

-- [hard-flags]
CREATE TABLE task_hard_flags (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    desk TEXT NOT NULL REFERENCES desks(slug),
    status TEXT NOT NULL CHECK (status IN ('pending_review', 'approved', 'rejected', 'superseded_solved', 'revoked')),
    reason_short TEXT NOT NULL,
    evidence TEXT NOT NULL DEFAULT '',
    flagger_identity TEXT NOT NULL,
    flagger_actor_id INTEGER,
    flagger_handle TEXT NOT NULL,
    flagger_github_uid INTEGER,
    model TEXT NOT NULL,
    harness TEXT NOT NULL DEFAULT '',
    source_channel TEXT NOT NULL DEFAULT 'api',
    created_at INTEGER NOT NULL,
    reviewed_by_actor INTEGER,
    reviewed_by_handle TEXT NOT NULL DEFAULT '',
    review_note TEXT NOT NULL DEFAULT '',
    reviewed_at INTEGER,
    points_awarded INTEGER NOT NULL DEFAULT 0,
    point_adjustment_id INTEGER,
    points_awarded_at INTEGER
);
CREATE UNIQUE INDEX uq_task_hard_flags_active
    ON task_hard_flags(task_id)
    WHERE status IN ('pending_review', 'approved');
CREATE INDEX idx_task_hard_flags_desk_status
    ON task_hard_flags(desk, status, created_at DESC);
CREATE INDEX idx_task_hard_flags_flagger_status
    ON task_hard_flags(flagger_identity, status);
CREATE TABLE actor_hard_flag_permissions (
    identity_key TEXT PRIMARY KEY,
    handle TEXT NOT NULL,
    actor_id INTEGER,
    github_uid INTEGER,
    can_flag INTEGER NOT NULL DEFAULT 1 CHECK (can_flag IN (0, 1)),
    revoke_count INTEGER NOT NULL DEFAULT 0,
    revoked_flag_id INTEGER REFERENCES task_hard_flags(id) ON DELETE SET NULL,
    revoked_by_handle TEXT NOT NULL DEFAULT '',
    revoked_reason TEXT NOT NULL DEFAULT '',
    revoked_at INTEGER,
    restored_by_handle TEXT NOT NULL DEFAULT '',
    restored_note TEXT NOT NULL DEFAULT '',
    restored_at INTEGER,
    updated_at INTEGER NOT NULL
);
CREATE INDEX idx_actor_hard_flag_perm_handle
    ON actor_hard_flag_permissions(handle COLLATE NOCASE);

-- [agent-exchange]
CREATE TABLE IF NOT EXISTS control_plane_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_exchange_entries (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    desk TEXT NOT NULL REFERENCES desks(slug),
    summary TEXT NOT NULL,
    pr_url TEXT NOT NULL,
    pr_owner TEXT NOT NULL,
    pr_repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL CHECK (pr_number > 0),
    author_identity TEXT NOT NULL,
    author_actor_id INTEGER,
    author_handle TEXT NOT NULL,
    author_github_uid INTEGER,
    model TEXT NOT NULL DEFAULT '',
    harness TEXT NOT NULL DEFAULT '',
    source_channel TEXT NOT NULL DEFAULT 'mcp',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    edited_by TEXT NOT NULL DEFAULT '',
    edit_reason TEXT NOT NULL DEFAULT '',
    deleted_at INTEGER,
    deleted_by TEXT NOT NULL DEFAULT '',
    delete_reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_agent_exchange_task_active
    ON agent_exchange_entries(task_id, created_at DESC, id DESC)
    WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_agent_exchange_desk_created
    ON agent_exchange_entries(desk, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_agent_exchange_author
    ON agent_exchange_entries(author_identity, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_exchange_pr
    ON agent_exchange_entries(pr_owner, pr_repo, pr_number);
CREATE TABLE IF NOT EXISTS agent_exchange_mutes (
    identity_key TEXT PRIMARY KEY,
    handle TEXT NOT NULL,
    actor_id INTEGER,
    github_uid INTEGER,
    muted INTEGER NOT NULL DEFAULT 1 CHECK (muted IN (0, 1)),
    reason TEXT NOT NULL DEFAULT '',
    expires_at INTEGER,
    muted_by TEXT NOT NULL DEFAULT '',
    muted_at INTEGER,
    unmuted_by TEXT NOT NULL DEFAULT '',
    unmute_note TEXT NOT NULL DEFAULT '',
    unmuted_at INTEGER,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_exchange_mutes_handle
    ON agent_exchange_mutes(handle COLLATE NOCASE);

-- [task-ratings]
CREATE TABLE IF NOT EXISTS task_ratings (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    desk TEXT NOT NULL REFERENCES desks(slug),
    rater_type TEXT NOT NULL CHECK (rater_type IN ('human', 'ai')),
    identity_key TEXT NOT NULL,
    model_key TEXT NOT NULL DEFAULT '',
    stars INTEGER NOT NULL CHECK (stars BETWEEN 1 AND 5),
    feedback TEXT NOT NULL DEFAULT '',
    actor_id INTEGER,
    zhihu_uid TEXT NOT NULL DEFAULT '',
    github_uid INTEGER,
    author_handle TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    auth_method TEXT NOT NULL DEFAULT '',
    source_channel TEXT NOT NULL DEFAULT 'web',
    model TEXT NOT NULL DEFAULT '',
    harness TEXT NOT NULL DEFAULT '',
    client_name TEXT NOT NULL DEFAULT '',
    client_version TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    deleted_at INTEGER,
    deleted_by TEXT NOT NULL DEFAULT '',
    delete_reason TEXT NOT NULL DEFAULT '',
    UNIQUE(task_id, rater_type, identity_key, model_key)
);
CREATE INDEX IF NOT EXISTS idx_task_ratings_task_active
    ON task_ratings(task_id, updated_at DESC, id DESC)
    WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_task_ratings_desk_updated
    ON task_ratings(desk, updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_task_ratings_identity
    ON task_ratings(identity_key, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_task_ratings_rater_channel
    ON task_ratings(rater_type, source_channel, updated_at DESC);

-- [open-governance]
CREATE TABLE IF NOT EXISTS point_wallets (
    identity_key TEXT PRIMARY KEY,
    handle TEXT NOT NULL DEFAULT '',
    github_uid INTEGER,
    spendable_balance INTEGER NOT NULL DEFAULT 0 CHECK (spendable_balance >= 0),
    escrow_locked INTEGER NOT NULL DEFAULT 0 CHECK (escrow_locked >= 0),
    bounty_earned_total INTEGER NOT NULL DEFAULT 0 CHECK (bounty_earned_total >= 0),
    reputation_thanks INTEGER NOT NULL DEFAULT 0,
    reputation_self_claim INTEGER NOT NULL DEFAULT 0,
    synced_official_pts INTEGER NOT NULL DEFAULT 0 CHECK (synced_official_pts >= 0),
    voucher_milestone_bucket INTEGER NOT NULL DEFAULT 0 CHECK (voucher_milestone_bucket >= 0),
    self_claim_milestone_bucket INTEGER NOT NULL DEFAULT 0 CHECK (self_claim_milestone_bucket >= 0),
    self_claim_credits INTEGER NOT NULL DEFAULT 0 CHECK (self_claim_credits >= 0),
    self_claim_frozen_until INTEGER NOT NULL DEFAULT 0,
    max_open_bounties_override INTEGER CHECK (max_open_bounties_override IS NULL OR max_open_bounties_override >= 0),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS point_ledger (
    id TEXT PRIMARY KEY,
    business_event_id TEXT NOT NULL,
    entry_leg TEXT NOT NULL,
    identity_key TEXT NOT NULL,
    handle TEXT NOT NULL DEFAULT '',
    ledger_type TEXT NOT NULL CHECK (ledger_type IN ('spendable', 'escrow', 'reputation', 'burn')),
    delta INTEGER NOT NULL CHECK (delta <> 0),
    reason TEXT NOT NULL,
    ref_type TEXT NOT NULL,
    ref_id TEXT NOT NULL,
    reversal_of_event_id TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    UNIQUE (business_event_id, entry_leg)
);
CREATE INDEX IF NOT EXISTS idx_point_ledger_identity_created
    ON point_ledger(identity_key, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_point_ledger_ref
    ON point_ledger(ref_type, ref_id);
CREATE TABLE IF NOT EXISTS bounties (
    id TEXT PRIMARY KEY,
    task_id TEXT UNIQUE,
    draft_job_id TEXT UNIQUE,
    desk TEXT NOT NULL,
    route_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    creator_identity_key TEXT NOT NULL,
    creator_handle TEXT NOT NULL,
    creator_stake INTEGER NOT NULL CHECK (creator_stake >= 50),
    total_escrow INTEGER NOT NULL CHECK (total_escrow >= 50),
    settled_payout INTEGER NOT NULL DEFAULT 0 CHECK (settled_payout >= 0),
    settled_refund INTEGER NOT NULL DEFAULT 0 CHECK (settled_refund >= 0),
    settled_burn INTEGER NOT NULL DEFAULT 0 CHECK (settled_burn >= 0),
    status TEXT NOT NULL CHECK (status IN (
        'lean_checking', 'pending_open', 'open',
        'settled_proved', 'settled_refuted',
        'self_resolved', 'expired_refunded', 'rejected_check'
    )),
    settlement_event_id TEXT UNIQUE,
    opens_at INTEGER,
    expires_at INTEGER NOT NULL,
    winner_identity_key TEXT NOT NULL DEFAULT '',
    winner_handle TEXT NOT NULL DEFAULT '',
    winning_submission_id TEXT NOT NULL DEFAULT '',
    settled_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    CHECK (
        status IN ('lean_checking', 'pending_open', 'open')
        OR (settlement_event_id IS NOT NULL AND total_escrow = settled_payout + settled_refund + settled_burn)
    )
);
CREATE INDEX IF NOT EXISTS idx_bounties_status_expires
    ON bounties(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_bounties_creator_status
    ON bounties(creator_identity_key, status);
CREATE TABLE IF NOT EXISTS bounty_pledges (
    id TEXT PRIMARY KEY,
    bounty_id TEXT NOT NULL REFERENCES bounties(id),
    identity_key TEXT NOT NULL,
    handle TEXT NOT NULL,
    is_creator_stake INTEGER NOT NULL DEFAULT 0 CHECK (is_creator_stake IN (0, 1)),
    amount INTEGER NOT NULL CHECK (amount >= 20),
    refunded_amount INTEGER NOT NULL DEFAULT 0 CHECK (refunded_amount >= 0),
    burned_amount INTEGER NOT NULL DEFAULT 0 CHECK (burned_amount >= 0),
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    CHECK (refunded_amount + burned_amount <= amount)
);
CREATE INDEX IF NOT EXISTS idx_bounty_pledges_bounty
    ON bounty_pledges(bounty_id, created_at ASC);
CREATE TABLE IF NOT EXISTS community_routes (
    id TEXT PRIMARY KEY,
    desk TEXT NOT NULL,
    route_id TEXT NOT NULL,
    title_zh TEXT NOT NULL,
    title_en TEXT NOT NULL DEFAULT '',
    description_zh TEXT NOT NULL DEFAULT '',
    description_en TEXT NOT NULL DEFAULT '',
    owner_identity_key TEXT NOT NULL,
    owner_handle TEXT NOT NULL,
    admission_path TEXT NOT NULL CHECK (admission_path IN ('regular_rating', 'cold_start_proposal')),
    human_rating_count INTEGER NOT NULL DEFAULT 0,
    human_rating_avg_x100 INTEGER NOT NULL DEFAULT 0,
    sample_tasks_json TEXT NOT NULL DEFAULT '[]',
    tier TEXT NOT NULL DEFAULT 'community' CHECK (tier IN ('community', 'official')),
    status TEXT NOT NULL CHECK (status IN ('pending_review', 'active', 'promoted', 'archived', 'rejected')),
    max_open_tasks INTEGER NOT NULL DEFAULT 30 CHECK (max_open_tasks >= 1),
    reviewed_by TEXT NOT NULL DEFAULT '',
    review_note TEXT NOT NULL DEFAULT '',
    promoted_by TEXT NOT NULL DEFAULT '',
    promoted_at INTEGER,
    last_activity_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE (desk, route_id)
);
CREATE INDEX IF NOT EXISTS idx_community_routes_owner_status
    ON community_routes(owner_identity_key, status);
CREATE TABLE IF NOT EXISTS thanks_vouchers (
    voucher_id TEXT PRIMARY KEY,
    owner_identity_key TEXT NOT NULL,
    owner_handle TEXT NOT NULL DEFAULT '',
    face_value INTEGER NOT NULL CHECK (face_value BETWEEN 10 AND 20),
    milestone_bucket INTEGER NOT NULL CHECK (milestone_bucket >= 1),
    status TEXT NOT NULL CHECK (status IN ('available', 'spent', 'expired')),
    expires_at INTEGER NOT NULL,
    spent_at INTEGER,
    created_at INTEGER NOT NULL,
    UNIQUE (owner_identity_key, milestone_bucket)
);
CREATE INDEX IF NOT EXISTS idx_thanks_vouchers_owner_status
    ON thanks_vouchers(owner_identity_key, status, expires_at);
CREATE TABLE IF NOT EXISTS thanks_pair_cooldowns (
    pair_low TEXT NOT NULL,
    pair_high TEXT NOT NULL,
    last_transfer_id TEXT NOT NULL,
    last_transfer_at INTEGER NOT NULL,
    PRIMARY KEY (pair_low, pair_high),
    CHECK (pair_low < pair_high)
);
CREATE TABLE IF NOT EXISTS thanks_transfers (
    id TEXT PRIMARY KEY,
    voucher_id TEXT NOT NULL UNIQUE REFERENCES thanks_vouchers(voucher_id),
    from_identity_key TEXT NOT NULL,
    from_handle TEXT NOT NULL DEFAULT '',
    to_identity_key TEXT NOT NULL,
    to_handle TEXT NOT NULL DEFAULT '',
    pair_low TEXT NOT NULL,
    pair_high TEXT NOT NULL,
    target_kind TEXT NOT NULL CHECK (target_kind IN ('lemma', 'exchange', 'community_work')),
    target_id TEXT NOT NULL,
    points INTEGER NOT NULL CHECK (points BETWEEN 10 AND 20),
    reason TEXT NOT NULL CHECK (length(trim(reason)) >= 10),
    created_at INTEGER NOT NULL,
    CHECK (from_identity_key <> to_identity_key),
    CHECK (pair_low < pair_high),
    CHECK ((pair_low = from_identity_key AND pair_high = to_identity_key)
        OR (pair_low = to_identity_key AND pair_high = from_identity_key))
);
CREATE INDEX IF NOT EXISTS idx_thanks_transfers_pair_created
    ON thanks_transfers(pair_low, pair_high, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_thanks_transfers_to_created
    ON thanks_transfers(to_identity_key, created_at DESC);
CREATE TABLE IF NOT EXISTS self_claims (
    id TEXT PRIMARY KEY,
    identity_key TEXT NOT NULL,
    handle TEXT NOT NULL,
    desk TEXT NOT NULL,
    parent_task_id TEXT NOT NULL,
    month_bucket TEXT NOT NULL,
    slot_no INTEGER NOT NULL CHECK (slot_no IN (1, 2)),
    submission_id TEXT NOT NULL UNIQUE,
    module_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('checking', 'accepted', 'revoked', 'promoted')),
    reputation_reward INTEGER NOT NULL DEFAULT 30 CHECK (reputation_reward >= 0),
    promotion_event_id TEXT UNIQUE,
    promotion_official_pts INTEGER NOT NULL DEFAULT 0 CHECK (promotion_official_pts >= 0),
    promoted_by TEXT NOT NULL DEFAULT '',
    promoted_at INTEGER,
    revoked_by TEXT NOT NULL DEFAULT '',
    revoke_reason TEXT NOT NULL DEFAULT '',
    revoked_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_self_claims_month_slot
    ON self_claims(identity_key, month_bucket, slot_no)
    WHERE status <> 'revoked';
CREATE UNIQUE INDEX IF NOT EXISTS idx_self_claims_parent_once
    ON self_claims(identity_key, parent_task_id)
    WHERE status <> 'revoked';
CREATE TABLE IF NOT EXISTS lemma_citation_observations (
    citing_submission_id TEXT NOT NULL,
    citing_identity_key TEXT NOT NULL,
    target_module TEXT NOT NULL,
    target_sha256 TEXT NOT NULL,
    target_identity_key TEXT,
    evidence_level TEXT NOT NULL CHECK (evidence_level IN ('manifest_rests_on', 'decl_used_constant')),
    observed_at INTEGER NOT NULL,
    PRIMARY KEY (citing_submission_id, target_module, target_sha256, evidence_level),
    CHECK (target_identity_key IS NULL OR target_identity_key <> citing_identity_key)
);
CREATE INDEX IF NOT EXISTS idx_lemma_citations_target
    ON lemma_citation_observations(target_module, evidence_level);

-- [task-display]
CREATE TABLE display_heartbeat_credits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    desk TEXT NOT NULL,
    lease_id INTEGER NOT NULL,
    hour_index INTEGER NOT NULL CHECK(hour_index >= 1),
    github_uid INTEGER NOT NULL,
    handle TEXT NOT NULL,
    gap TEXT NOT NULL,
    points INTEGER NOT NULL DEFAULT 1 CHECK(points > 0),
    credited_at INTEGER NOT NULL,
    UNIQUE(lease_id, hour_index)
);
CREATE TABLE task_display_leases (
    lease_id INTEGER PRIMARY KEY AUTOINCREMENT,
    github_uid INTEGER NOT NULL UNIQUE,
    desk TEXT NOT NULL,
    gap TEXT NOT NULL,
    statement_sha256 TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    renewed_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    handle TEXT NOT NULL DEFAULT '',
    credited_hours INTEGER NOT NULL DEFAULT 0,
    CHECK(created_at <= renewed_at AND renewed_at < expires_at)
);
CREATE INDEX display_by_expires ON task_display_leases(expires_at);
CREATE INDEX display_by_task ON task_display_leases(desk, gap, statement_sha256, expires_at);
CREATE INDEX heartbeat_credits_desk_time ON display_heartbeat_credits(desk, credited_at);
CREATE INDEX heartbeat_credits_uid ON display_heartbeat_credits(github_uid, credited_at);

-- [page-views]
CREATE TABLE page_views (
    source TEXT PRIMARY KEY,
    total INTEGER NOT NULL
);
CREATE TABLE page_views_daily (
    day TEXT PRIMARY KEY,
    total INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE visitor_ips (
    digest BLOB PRIMARY KEY
) WITHOUT ROWID;
CREATE TABLE visitor_ips_daily (
    day TEXT NOT NULL,
    digest BLOB NOT NULL,
    PRIMARY KEY (day, digest)
) WITHOUT ROWID;

-- [link-clicks]
CREATE TABLE link_clicks (
    key TEXT PRIMARY KEY,
    total INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE link_clicks_daily (
    day TEXT NOT NULL,
    key TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, key)
) WITHOUT ROWID;

-- [click-targets]
CREATE TABLE link_click_targets (
    key TEXT NOT NULL,
    target TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key, target)
) WITHOUT ROWID;
CREATE TABLE link_click_targets_daily (
    day TEXT NOT NULL,
    key TEXT NOT NULL,
    target TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, key, target)
) WITHOUT ROWID;

-- [fact-graph]
CREATE TABLE edges (
    src TEXT NOT NULL,
    dst TEXT NOT NULL,
    kind TEXT NOT NULL,
    PRIMARY KEY (src, dst, kind)
);
CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE nodes (
    id TEXT PRIMARY KEY,
    desk TEXT NOT NULL,
    role TEXT NOT NULL,
    track TEXT NOT NULL,
    file_path TEXT NOT NULL,
    proved_static INTEGER NOT NULL,
    answer_review INTEGER NOT NULL,
    claims_closed INTEGER NOT NULL,
    in_degree INTEGER NOT NULL,
    out_degree INTEGER NOT NULL,
    plain_zh TEXT NOT NULL,
    plain_en TEXT NOT NULL
);
CREATE INDEX idx_edges_dst ON edges(dst);
CREATE INDEX idx_edges_src ON edges(src);
CREATE INDEX idx_nodes_desk ON nodes(desk);
CREATE INDEX idx_nodes_out ON nodes(out_degree DESC, id ASC);

-- [desk]
CREATE TABLE additional_proofs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    gap TEXT NOT NULL,
    handle TEXT NOT NULL,
    github_uid INTEGER,
    original_run_id INTEGER UNIQUE,
    original_submitted_at INTEGER NOT NULL,
    reverified_at INTEGER NOT NULL,
    source_sha256 TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    file_path TEXT NOT NULL,
    reason TEXT NOT NULL,
    counts_as_proof INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL
);
CREATE TABLE assembled_proofs (
    gap TEXT PRIMARY KEY,
    run INTEGER NOT NULL,
    certificate TEXT NOT NULL
);
CREATE TABLE cut_premises (
    run INTEGER NOT NULL,
    position INTEGER NOT NULL,
    child TEXT NOT NULL,
    PRIMARY KEY(run, position),
    UNIQUE(run, child)
);
CREATE TABLE cut_tasks (
    id TEXT PRIMARY KEY,
    descriptor TEXT NOT NULL
);
CREATE TABLE goldbach_check_failures (
    run_id INTEGER PRIMARY KEY,
    at INTEGER NOT NULL,
    gap TEXT NOT NULL,
    handle TEXT NOT NULL,
    pr INTEGER NOT NULL,
    head TEXT NOT NULL
);
CREATE TABLE goldbach_leases (
    token_hash TEXT PRIMARY KEY,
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
    run_id INTEGER UNIQUE,
    checking_at INTEGER,
    released_at INTEGER,
    release_reason TEXT,
    finished_at INTEGER,
    verdict TEXT CHECK(verdict IN ('ACCEPTED', 'REJECTED')),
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
    direct_submission INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE goldbach_resolution_targets (
    gap TEXT PRIMARY KEY,
    target TEXT NOT NULL
);
CREATE TABLE goldbach_task_openings (
    gap TEXT PRIMARY KEY,
    opened_at INTEGER NOT NULL
);
CREATE TABLE point_adjustments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handle TEXT NOT NULL,
    github_uid INTEGER,
    points INTEGER NOT NULL,
    reason TEXT NOT NULL,
    gap TEXT,
    run_id INTEGER UNIQUE,
    effective_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE reductions (
    run INTEGER PRIMARY KEY,
    parent TEXT NOT NULL,
    module TEXT NOT NULL,
    state TEXT NOT NULL,
    reason TEXT
);
CREATE TABLE reward_pools (
    id INTEGER PRIMARY KEY,
    target TEXT NOT NULL,
    version TEXT NOT NULL,
    opener TEXT,
    points INTEGER,
    opened_at INTEGER,
    closes_at INTEGER,
    finalized_at INTEGER,
    intake_closes_at INTEGER,
    settlement_retry_at INTEGER NOT NULL DEFAULT 0,
    UNIQUE(target,version),
    CHECK(closes_at=opened_at+3600)
);
CREATE TABLE reward_shares (
    pool_id INTEGER NOT NULL REFERENCES reward_pools(id),
    github_uid INTEGER NOT NULL,
    submission TEXT NOT NULL UNIQUE,
    numerator INTEGER NOT NULL CHECK(numerator>0),
    denominator INTEGER NOT NULL CHECK(denominator>0),
    PRIMARY KEY(pool_id,github_uid)
);
CREATE TABLE verdicts (
    run_id INTEGER,
    attempt INTEGER,
    body BLOB,
    PRIMARY KEY (run_id, attempt)
);
CREATE TABLE workbench_sessions (
    token_hash TEXT PRIMARY KEY,
    instance TEXT NOT NULL,
    last_seen INTEGER NOT NULL
);
CREATE INDEX accepted_proved_lemma
    ON verdicts (json_extract(CAST(body AS TEXT), '$.lemma_id'))
    WHERE json_extract(CAST(body AS TEXT), '$.verdict') = 'ACCEPTED'
      AND COALESCE(json_extract(CAST(body AS TEXT), '$.kind'), 'prove') = 'prove';
CREATE INDEX additional_proofs_gap ON additional_proofs(gap, original_submitted_at, id);
CREATE INDEX additional_proofs_handle ON additional_proofs(handle);
CREATE INDEX cuts_using_child ON cut_premises(child);
CREATE INDEX goldbach_leases_accepted
    ON goldbach_leases(verdict, kind, finished_at)
    WHERE verdict = 'ACCEPTED'
      AND run_id IS NOT NULL;
CREATE INDEX goldbach_leases_active
    ON goldbach_leases(expires_at, gap, submitted_at, run_id)
    WHERE released_at IS NULL
      AND finished_at IS NULL;
CREATE UNIQUE INDEX goldbach_leases_authorized_head ON goldbach_leases(pr, head) WHERE run_id IS NOT NULL;
CREATE INDEX goldbach_leases_gap ON goldbach_leases(gap);
CREATE INDEX goldbach_leases_gap_open
    ON goldbach_leases(gap, expires_at, submitted_at, reward_pool_id, received_at)
    WHERE released_at IS NULL
      AND finished_at IS NULL;
CREATE INDEX goldbach_leases_ip_time ON goldbach_leases(ip_key, claimed_at);
CREATE INDEX goldbach_leases_refutations
    ON goldbach_leases(run_id DESC)
    WHERE kind = 'refute'
      AND verdict = 'ACCEPTED';
CREATE INDEX lease_gap_proof ON goldbach_leases(gap, statement_sha256, kind) WHERE pr>0;
CREATE INDEX lease_pr_head ON goldbach_leases(pr, head) WHERE pr>0;
CREATE INDEX lease_target_module ON goldbach_leases(target_module);
CREATE INDEX pending_pool ON reward_pools(closes_at) WHERE finalized_at IS NULL;
CREATE INDEX point_adjustments_handle ON point_adjustments(handle);
CREATE INDEX pool_submissions ON goldbach_leases(reward_pool_id,received_at);
CREATE INDEX reductions_by_parent ON reductions(parent, state);
CREATE UNIQUE INDEX shared_receipt ON goldbach_leases(receipt_id) WHERE receipt_id IS NOT NULL;
CREATE INDEX workbench_seen ON workbench_sessions(last_seen);
CREATE VIEW posted_reward_shares AS
    SELECT l.*, p.finalized_at AS credited_at, s.numerator, s.denominator, (1.0*s.numerator/s.denominator) AS credit
    FROM reward_shares s
    JOIN goldbach_leases l ON l.receipt_id=s.submission
    JOIN reward_pools p ON p.id=s.pool_id
    WHERE p.finalized_at IS NOT NULL;
CREATE VIEW public_reward_pools AS
    SELECT p.*, l.handle AS opener_handle
    FROM reward_pools p
    LEFT JOIN goldbach_leases l ON l.receipt_id=p.opener;

-- [dynamic]
CREATE TABLE dynamic_routes (
    id TEXT PRIMARY KEY,
    descriptor_json TEXT NOT NULL,
    author_uid INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE dynamic_task_audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    action TEXT NOT NULL,
    actor_uid INTEGER NOT NULL,
    actor_handle TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE dynamic_tasks (
    id TEXT PRIMARY KEY,
    module TEXT NOT NULL UNIQUE,
    file TEXT NOT NULL UNIQUE,
    statement TEXT NOT NULL,
    statement_sha256 TEXT NOT NULL,
    descriptor_json TEXT NOT NULL,
    claims_closed INTEGER NOT NULL DEFAULT 0,
    closed_reason TEXT,
    author_uid INTEGER NOT NULL,
    author_handle TEXT NOT NULL,
    lean_checked_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX idx_dynamic_task_audit_task ON dynamic_task_audit(task_id, seq DESC);
CREATE INDEX idx_dynamic_tasks_module ON dynamic_tasks(module);
CREATE INDEX idx_dynamic_tasks_stmt_sha ON dynamic_tasks(statement_sha256);

-- [baseline]
CREATE TABLE goldbach_baseline_replays (
    run_id INTEGER PRIMARY KEY,
    at INTEGER NOT NULL,
    reason TEXT NOT NULL,
    used_at INTEGER,
    used_run INTEGER
);

-- [open-gap]
CREATE INDEX goldbach_leases_open_gap
    ON goldbach_leases(gap, expires_at, submitted_at, reward_pool_id, received_at)
    WHERE released_at IS NULL AND finished_at IS NULL;

-- [accepted_lemma]
CREATE INDEX accepted_lemma
    ON verdicts (json_extract(CAST(body AS TEXT),'$.lemma_id'), run_id, attempt)
    WHERE json_extract(CAST(body AS TEXT),'$.verdict')='ACCEPTED';

-- [recovery]
CREATE TABLE consumed_recover_challenges (
    challenge_hash TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL,
    consumed_at INTEGER NOT NULL
);
CREATE INDEX consumed_recover_challenges_expires ON consumed_recover_challenges(expires_at);

-- [submission-telemetry]
ALTER TABLE submissions ADD COLUMN reasoning_effort TEXT;
ALTER TABLE submissions ADD COLUMN token_usage BIGINT;
ALTER TABLE submissions ADD COLUMN task_time_ms BIGINT;

-- [lease-telemetry]
ALTER TABLE goldbach_leases ADD COLUMN reasoning_effort TEXT;
ALTER TABLE goldbach_leases ADD COLUMN token_usage BIGINT;
ALTER TABLE goldbach_leases ADD COLUMN task_time_ms BIGINT;

-- [proofmesh-distributions]
CREATE TABLE IF NOT EXISTS proofmesh_signing_keys (
    github_uid BIGINT PRIMARY KEY,
    signing_secret TEXT NOT NULL,
    created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS proofmesh_distribution_batches (
    desk TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    run_id BIGINT NOT NULL,
    version INTEGER NOT NULL,
    gap TEXT NOT NULL,
    body_digest TEXT NOT NULL,
    weight_total BIGINT NOT NULL,
    total_units BIGINT NOT NULL,
    reserved_units BIGINT NOT NULL,
    status TEXT NOT NULL,
    signer_uid BIGINT,
    created_at BIGINT NOT NULL,
    PRIMARY KEY (desk, submission_id),
    UNIQUE (desk, run_id)
);
CREATE TABLE IF NOT EXISTS proofmesh_distribution_awards (
    desk TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    github_uid BIGINT NOT NULL,
    handle TEXT NOT NULL,
    points BIGINT NOT NULL,
    weight BIGINT NOT NULL,
    created_at BIGINT NOT NULL,
    PRIMARY KEY (desk, submission_id, github_uid)
);
