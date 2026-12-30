"""Reviewed source DDL for the offline migration. Never run service initializers on a backup."""

from contextlib import closing
from functools import lru_cache
import os
from pathlib import Path
import re
import sqlite3


# File stems, not inferred from user-controlled sqlite_schema or from the current task desk.
DESKS = (
    "verdicts", "erdos", "hash-collision-lab", "joshi-abc", "legendre", "log-rank",
    "neg-moments", "no-three-in-line", "odd-perfect", "quadratic-primes",
    "sieve-parity", "square-packing", "twin-primes",
)
SOURCES = DESKS + (
    "platform", "actor-moderation", "github-device", "contributor-links",
    "task-display", "page-views", "link-clicks", "fact-graph",
)

# The historical and staging inventories are both supported. Do not infer an
# arbitrary new desk from an untrusted file name, or accept a partial snapshot.
EXTRA_DESKS = ("planar-jacobian", "tfc")
ALL_DESKS = DESKS + EXTRA_DESKS
ALL_SOURCES = SOURCES + EXTRA_DESKS
NEVER_INITIALIZED_VERDICTS = frozenset(("legendre", "sieve-parity", *EXTRA_DESKS))


def desk_names(names):
    return tuple(name for name in ALL_DESKS if name in names)


def source_names(state):
    """Select one complete source inventory; files.inputs checks each path."""
    if any(os.path.lexists(state / (name + ".sqlite3" + suffix))
           for name in EXTRA_DESKS for suffix in ("", "-wal", "-shm", "-journal")):
        return ALL_SOURCES
    return SOURCES


POINT_TABLES = frozenset({"point_redemptions", "point_claim_priority"})
POINT_OBJECTS = frozenset({*(('table', table) for table in POINT_TABLES),
                           ('index', 'point_redemptions_uid')})


def has_points(tables):
    present = POINT_TABLES.intersection(tables)
    if present and present != POINT_TABLES:
        raise ValueError("积分表不完整")
    return bool(present)


def create_points(conn):
    for statement in _sections()["points"].split(";"):
        if statement.strip():
            conn.execute(statement)


CLICK_TARGETS = frozenset({"link_click_targets", "link_click_targets_daily"})
HARD_FLAG_TABLES = frozenset({"task_hard_flags", "actor_hard_flag_permissions"})
AGENT_EXCHANGE_TABLES = frozenset({
    "control_plane_settings",
    "agent_exchange_entries",
    "agent_exchange_mutes",
})
AGENT_EXCHANGE_OBJECTS = frozenset({
    *(("table", table) for table in AGENT_EXCHANGE_TABLES),
    ("index", "idx_agent_exchange_task_active"),
    ("index", "idx_agent_exchange_desk_created"),
    ("index", "idx_agent_exchange_author"),
    ("index", "idx_agent_exchange_pr"),
    ("index", "idx_agent_exchange_mutes_handle"),
})
TASK_RATING_TABLES = frozenset({"task_ratings"})
TASK_RATING_TAGS_COLUMN = "tags_json TEXT NOT NULL DEFAULT '[]'"
TASK_RATING_OBJECTS = frozenset({
    *(("table", table) for table in TASK_RATING_TABLES),
    ("index", "idx_task_ratings_task_active"),
    ("index", "idx_task_ratings_desk_updated"),
    ("index", "idx_task_ratings_identity"),
    ("index", "idx_task_ratings_rater_channel"),
})
PAPER_TABLES = frozenset({"site_papers","site_admin_profiles","site_admin_invites","site_admin_logs"})
PAPER_OBJECTS = frozenset(("table", name) for name in PAPER_TABLES)
PARTICIPANT_TABLES = frozenset({'participant_checkouts', 'participant_payments', 'participant_subscriptions'})
PARTICIPANT_OBJECTS = frozenset(('table', name) for name in PARTICIPANT_TABLES) | {
    ('index', 'participant_payment_latest')}
ACCESS_COLUMN = "access_type TEXT NOT NULL DEFAULT 'subscription'"
PROOFMESH_TABLES = frozenset({
    "proofmesh_signing_keys",
    "proofmesh_distribution_batches",
    "proofmesh_distribution_awards",
})
PROOFMESH_OBJECTS = frozenset({*(("table", table) for table in PROOFMESH_TABLES)})
SHARED_STORES = frozenset({"actor-moderation", "github-device", "contributor-links",
                           "task-display", "page-views", "link-clicks"})


def has_click_targets(tables):
    """Older snapshots have neither table; a partial upgrade is never accepted."""
    present = CLICK_TARGETS.intersection(tables)
    if present and present != CLICK_TARGETS:
        raise ValueError(f"link-clicks 目标点击表缺失 {sorted(CLICK_TARGETS - present)}")
    return bool(present)


def has_hard_flags(tables):
    """Both hard-flag tables upgrade together; reject a partial migration."""
    present = HARD_FLAG_TABLES.intersection(tables)
    if present and present != HARD_FLAG_TABLES:
        raise ValueError(f"platform 超难题标记表缺失 {sorted(HARD_FLAG_TABLES - present)}")
    return bool(present)


def has_agent_exchange(tables):
    """All three agent-exchange tables upgrade together; reject a partial migration."""
    present = AGENT_EXCHANGE_TABLES.intersection(tables)
    if present and present != AGENT_EXCHANGE_TABLES:
        raise ValueError(f"platform AI 交流表缺失 {sorted(AGENT_EXCHANGE_TABLES - present)}")
    return bool(present)


def create_agent_exchange(conn):
    for statement in _sections()["agent-exchange"].split(";"):
        if statement.strip():
            conn.execute(statement)


def has_task_ratings(tables):
    """Task ratings table upgrades atomically."""
    present = TASK_RATING_TABLES.intersection(tables)
    if present and present != TASK_RATING_TABLES:
        raise ValueError(f"platform 题目评价表缺失 {sorted(TASK_RATING_TABLES - present)}")
    return bool(present)


LECK_OBSERVATION_OBJECTS = frozenset({
    ("table", "leck_observation_events"),
    ("index", "idx_leck_observation_received"),
    ("index", "idx_leck_observation_job"),
})
SUBMISSIONS_ACTIVE_INDEX_OBJECTS = frozenset({
    ("index", "idx_submissions_active_state"),
})
BATCH4_PERF_INDEX_OBJECTS = frozenset({
    ("index", "idx_submissions_accepted_lower_handle"),
    ("index", "idx_submissions_created_id"),
    ("index", "idx_task_hard_flags_approved_lower_flagger"),
    ("index", "goldbach_leases_direct_uid_time"),
})


def create_submissions_active_index(conn):
    for statement in _sections()["submissions-active-state"].split(";"):
        if statement.strip():
            conn.execute(statement)


def create_batch4_perf_indexes(conn, *, include_hard_flags=True, include_desk_direct_uid=False):
    for section in (
        "submissions-perf-indexes",
        *(("hard-flags-perf-indexes",) if include_hard_flags else ()),
        *(("direct-uid-index",) if include_desk_direct_uid else ()),
    ):
        for statement in _sections()[section].split(";"):
            if statement.strip():
                conn.execute(statement)


@lru_cache(maxsize=1)
def _expected_batch4_perf_indexes():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE submissions (id TEXT, handle TEXT, state TEXT, created_at INTEGER)")
        db.execute("CREATE TABLE task_hard_flags (flagger_handle TEXT, status TEXT, points_awarded INTEGER)")
        db.execute("CREATE TABLE goldbach_leases (desk TEXT, github_uid INTEGER, claimed_at INTEGER, direct_submission INTEGER)")
        create_batch4_perf_indexes(db, include_hard_flags=True, include_desk_direct_uid=False)
        db.execute(
            "CREATE INDEX IF NOT EXISTS goldbach_leases_direct_uid_time "
            "ON goldbach_leases(desk, github_uid, claimed_at DESC) WHERE direct_submission = 1"
        )
        return {
            key: item for key, item in _catalog(db).items()
            if key in BATCH4_PERF_INDEX_OBJECTS
        }


def validate_batch4_perf_indexes(conn):
    actual = {
        key: item for key, item in _catalog(conn).items()
        if key in BATCH4_PERF_INDEX_OBJECTS
    }
    if not actual:
        return False
    expected = _expected_batch4_perf_indexes()
    for key, item in actual.items():
        if expected.get(key) != item:
            raise ValueError(f"batch4 perf index schema mismatch: {key[1]}")
    return True


@lru_cache(maxsize=1)
def _expected_submissions_active_index():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE submissions (state TEXT, desk TEXT, task_id TEXT)")
        create_submissions_active_index(db)
        return {
            key: item for key, item in _catalog(db).items()
            if key in SUBMISSIONS_ACTIVE_INDEX_OBJECTS
        }


def validate_submissions_active_index(conn):
    actual = {
        key: item for key, item in _catalog(conn).items()
        if key in SUBMISSIONS_ACTIVE_INDEX_OBJECTS
    }
    if actual and actual != _expected_submissions_active_index():
        raise ValueError("submissions active-state index schema mismatch")
    return bool(actual)


def create_leck_observation(conn):
    for statement in _sections()["leck-observation"].split(";"):
        if statement.strip():
            conn.execute(statement)


def validate_leck_observation(conn):
    actual = {key: item for key, item in _catalog(conn).items()
              if key in LECK_OBSERVATION_OBJECTS or item[0] == "leck_observation_events"}
    if actual and actual != _expected(("leck-observation",)):
        raise ValueError("Leck observation schema mismatch")
    return bool(actual)


def create_task_ratings(conn):
    for statement in _sections()["task-ratings"].split(";"):
        if statement.strip():
            conn.execute(statement)


def has_proofmesh(tables):
    """ProofMesh receiver tables upgrade atomically."""
    present = PROOFMESH_TABLES.intersection(tables)
    if present and present != PROOFMESH_TABLES:
        raise ValueError(f"ProofMesh 分账表缺失 {sorted(PROOFMESH_TABLES - present)}")
    return bool(present)


def create_proofmesh(conn):
    for statement in _sections()["proofmesh-distributions"].split(";"):
        if statement.strip():
            conn.execute(statement)


@lru_cache(maxsize=1)
def _sections():
    sql = Path(__file__).with_name("source_schemas.sql").read_text(encoding="utf-8")
    parts = re.split(r"^-- \[([a-z_-]+)\]$", sql, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2]))


def _history(name):
    if name in ("neg-moments", "sieve-parity", *EXTRA_DESKS):
        return []
    if name in ("erdos", "legendre", "odd-perfect"):
        return ["dynamic"]
    return ["dynamic", "baseline"]


TELEMETRY_COLUMNS = frozenset({"reasoning_effort", "token_usage", "task_time_ms"})


def has_telemetry(conn, table):
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    present = cols & TELEMETRY_COLUMNS
    if present and present != TELEMETRY_COLUMNS:
        raise ValueError(f"{table} 提交统计字段不完整")
    return bool(present)


def create_empty(conn, name, *, include_recovery=False, include_click_targets=False, include_account_views=False,
                 include_mirrored_logos=False, include_desk_profiles=False, include_hard_flags=False,
                 include_agent_exchange=False, include_task_ratings=False, include_open_gap=False,
                 include_telemetry=False, include_client_views=False, include_submissions_active_index=False):
    """Create a schema-only fixture matching the 2026-12-08 source or its dev upgrade."""
    if name not in ALL_SOURCES:
        raise ValueError(f"未知源库 {name}")
    if name not in ALL_DESKS:
        conn.executescript(_sections()[name])
        if name == "page-views" and include_account_views:
            conn.executescript(_sections()["account-views"])
        if name == "page-views" and include_client_views:
            conn.executescript(_sections()["client-views"])
        if name == "link-clicks" and include_click_targets:
            conn.executescript(_sections()["click-targets"])
        if name == "contributor-links" and include_mirrored_logos:
            conn.executescript(_sections()["mirrored-logos"])
        if name == "platform" and include_desk_profiles:
            conn.executescript(_sections()["desk-profiles"])
        if name == "platform" and include_hard_flags:
            conn.executescript(_sections()["hard-flags"])
        if name == "platform" and include_agent_exchange:
            conn.executescript(_sections()["agent-exchange"])
        if name == "platform" and include_task_ratings:
            conn.executescript(_sections()["task-ratings"])
        if name == "platform" and include_telemetry:
            conn.executescript(_sections()["submission-telemetry"])
        if name == "platform" and include_submissions_active_index:
            conn.executescript(_sections()["submissions-active-state"])
        return
    sections = ["desk", *_history(name)]
    if name != "hash-collision-lab":
        sections.append("accepted_lemma")
    if include_recovery:
        sections.append("recovery")
    if include_open_gap:
        sections.append("open-gap")
    if include_telemetry:
        sections.append("lease-telemetry")
    conn.executescript("\n".join(_sections()[section] for section in sections))


# Compare the reviewed statements token by token. Keep string literals (including case
# and whitespace) intact, in particular defaults, CHECK values and partial predicates.
_TOKEN = re.compile(r"""'(?:''|[^'])*'|"(?:""|[^"])*"|--[^\n]*|/\*.*?\*/|\w+|\S""", re.S)


def _signature(kind, sql):
    tokens = tuple(
        word if word.startswith(("'", '"')) else word.upper()
        for word in _TOKEN.findall(sql)
        if not word.startswith(("--", "/*"))
    )
    # The graph is copied byte-for-byte. Its reader unpacks SELECT * by position.
    if kind != "table" or tokens[2:3] in (("NODES",), ("EDGES",), ("META",)):
        return tokens
    # ALTER TABLE and a fresh dev initialization can yield different field orders.
    # Split at *outer* commas only. E.g. PRIMARY KEY(a,b) != PRIMARY KEY(b,a).
    if tokens[:2] != ("CREATE", "TABLE") or tokens[3:4] != ("(",):
        raise ValueError("不支持的建表语句")
    definitions = []
    depth = 0
    start = 4
    for i in range(start, len(tokens)):
        token = tokens[i]
        if not depth and token in (",", ")"):
            definitions.append(tokens[start:i])
            start = i + 1
            if token == ")":
                return tokens[:4], tuple(sorted(definitions)), tokens[i:]
        elif token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
    raise ValueError("建表语句未闭合")


def _catalog(conn, *, points_only=False, agent_exchange_only=False, task_ratings_only=False,
             papers_only=False, proofmesh_only=False, participants_only=False):
    result = {}
    # Implicit autoindexes (SQL NULL) follow from the checked UNIQUE/PK clauses.
    for kind, name, owner, sql in conn.execute(
        "SELECT type,name,tbl_name,sql FROM main.sqlite_schema WHERE sql IS NOT NULL"
    ):
        if kind == "table" and name in ("sqlite_stat1", "sqlite_stat4"):
            continue  # SQLite ANALYZE statistics are not business objects.
        key = (kind, name)
        if points_only and key not in POINT_OBJECTS and owner not in POINT_TABLES and name not in POINT_TABLES:
            continue
        if (agent_exchange_only and key not in AGENT_EXCHANGE_OBJECTS
                and owner not in AGENT_EXCHANGE_TABLES and name not in AGENT_EXCHANGE_TABLES):
            continue
        if (task_ratings_only and key not in TASK_RATING_OBJECTS
                and owner not in TASK_RATING_TABLES and name not in TASK_RATING_TABLES):
            continue
        if papers_only and owner not in PAPER_TABLES and name not in PAPER_TABLES:
            continue
        if (participants_only and key not in PARTICIPANT_OBJECTS
                and owner not in PARTICIPANT_TABLES and name not in PARTICIPANT_TABLES):
            continue
        if (proofmesh_only and key not in PROOFMESH_OBJECTS
                and owner not in PROOFMESH_TABLES and name not in PROOFMESH_TABLES):
            continue
        if key in result:
            raise ValueError(f"重复结构对象 {kind} {name}")
        result[key] = (owner, _signature(kind, sql))
    return result


@lru_cache(maxsize=None)
def _expected(sections):
    with closing(sqlite3.connect(":memory:")) as db:
        for section in sections:
            db.executescript(_sections()[section])
        return _catalog(db)


def validate_points(conn, *, desk=None):
    actual = _catalog(conn, points_only=True)
    if not actual:
        return False
    if actual != _expected(("points",)):
        raise ValueError("积分表结构不符")
    if desk is not None:
        for table in POINT_TABLES:
            if conn.execute(f"SELECT 1 FROM {table} WHERE desk COLLATE BINARY IS NOT ? LIMIT 1", (desk,)).fetchone():
                raise ValueError(f"{table} 积分记录的研究桌不符")
    return True


def validate_agent_exchange(conn):
    actual = _catalog(conn, agent_exchange_only=True)
    if not actual:
        return False
    if actual != _expected(("agent-exchange",)):
        raise ValueError("AI 交流表结构不符")
    return True


@lru_cache(maxsize=1)
def _expected_task_ratings_with_tags():
    with closing(sqlite3.connect(":memory:")) as db:
        create_task_ratings(db)
        db.execute("ALTER TABLE task_ratings ADD COLUMN " + TASK_RATING_TAGS_COLUMN)
        return _catalog(db)


def validate_task_ratings(conn):
    actual = _catalog(conn, task_ratings_only=True)
    if not actual:
        return False
    if actual not in (_expected(("task-ratings",)), _expected_task_ratings_with_tags()):
        raise ValueError("题目评价表结构不符")
    return True


def create_participants(db):
    if __package__.startswith('ops.'):
        from deploy import participant_billing
    else:
        import participant_billing
    participant_billing.setup(db)


def validate_participants(conn):
    actual = _catalog(conn, participants_only=True)
    access = [row[2:5] for row in conn.execute('PRAGMA table_info(sponsor_logos)') if row[1] == 'access_type']
    if access and (not actual or tuple(access[0]) != ('TEXT', 1, "'subscription'")):
        raise ValueError('Invalid participant access column')
    if not actual:
        return False
    with closing(sqlite3.connect(':memory:')) as db:
        create_participants(db)
        if actual != _catalog(db):
            raise ValueError('Participant billing schema mismatch')
    return True


def create_papers(db):
    from deploy.web.paper_schema import create
    create(db)


def validate_papers(conn):
    actual = _catalog(conn, papers_only=True)
    if not actual:
        return False
    with closing(sqlite3.connect(":memory:")) as db:
        create_papers(db)
        if actual != _catalog(db):
            raise ValueError("Paper library schema mismatch")
    return True


def validate_proofmesh(conn):
    actual = _catalog(conn, proofmesh_only=True)
    if not actual:
        return False
    if actual != _expected(("proofmesh-distributions",)):
        raise ValueError("ProofMesh 分账表结构不符")
    return True


@lru_cache(maxsize=4)
def _empty_desk_catalog(telemetry=False, points=False):
    # The auxiliary files found on 2026-12-10 contain the entire desk schema
    # except verdicts and its indexes. Match declarations, not just table names.
    sections = ("desk", "recovery") + (("lease-telemetry",) if telemetry else ())
    if points:
        sections += ("points",)
    return {key: entry for key, entry in _expected(sections).items() if entry[0] != "verdicts"}


def _check_empty_desk(conn, name, business, points=False):
    extra = sorted(t for kind, t in _empty_desk_catalog(points=points) if kind == "table" and t != "sqlite_sequence")
    for table in extra:
        if conn.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone():
            raise ValueError(f"{name}.{table} 附带研究桌表非空，无法确定归属")
    for table, in conn.execute("SELECT name FROM sqlite_sequence"):
        if ("table", table) not in business:
            raise ValueError(f"{name} 附带研究桌表或未知表含序列记录")
    return extra


def validate_empty_control_plane(conn):
    points = validate_points(conn)
    if _catalog(conn) != _empty_desk_catalog(has_telemetry(conn, "goldbach_leases"), points):
        raise ValueError("control_plane.sqlite3 占位库结构不符")
    _check_empty_desk(conn, "control_plane.sqlite3", {}, points)
    if (conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or conn.execute("PRAGMA foreign_key_check").fetchone()):
        raise ValueError("control_plane.sqlite3 占位库完整性异常")


def validate_history(records):
    """A freshly initialized desk must not silently replace a historical one."""
    desks = desk_names(records)
    existing = {name for name in desks if "dynamic_tasks" in records[name]["tables"]}
    expected = {name for name in desks if _history(name)}
    if existing != expected and (existing or any(records[n]["missing_recovery"] for n in desks)):
        raise ValueError("历史表清单与备份不符，禁止混用新建桌和历史桌")


def validate(conn, name):
    """Validate all objects and return only the proven-empty incidental desk tables."""
    if name not in ALL_SOURCES:
        raise ValueError(f"未知源库 {name}")
    actual = _catalog(conn)
    sections = [name]
    if name == "page-views" and ("table", "account_views_daily") in actual:
        sections.append("account-views")
    if name == "page-views" and ("table", "client_views_daily") in actual:
        sections.append("client-views")
    if name == "link-clicks" and has_click_targets(t for kind, t in actual if kind == "table"):
        sections.append("click-targets")
    if name == "contributor-links" and ("table", "mirrored_cdn_logos") in actual:
        sections.append("mirrored-logos")
    if name == "platform" and ("table", "desk_profiles") in actual:
        sections.append("desk-profiles")
    if name == "platform" and has_hard_flags(t for kind, t in actual if kind == "table"):
        sections.append("hard-flags")
    if name == "platform" and has_agent_exchange(t for kind, t in actual if kind == "table"):
        sections.append("agent-exchange")
    if name == "platform" and has_task_ratings(t for kind, t in actual if kind == "table"):
        sections.append("task-ratings")
    if name == "platform" and has_telemetry(conn, "submissions"):
        sections.append("submission-telemetry")
    if name == "platform" and ("index", "idx_submissions_active_state") in actual:
        sections.append("submissions-active-state")
    if name == "platform" and {
        ("index", "idx_submissions_accepted_lower_handle"),
        ("index", "idx_submissions_created_id"),
    }.issubset(actual):
        sections.append("submissions-perf-indexes")
    if name == "platform" and ("index", "idx_task_hard_flags_approved_lower_flagger") in actual:
        sections.append("hard-flags-perf-indexes")
    unopened = False
    if name in ALL_DESKS:
        sections = ["desk"]
        if validate_points(conn, desk="goldbach" if name == "verdicts" else name):
            sections.append("points")
        if has_telemetry(conn, "goldbach_leases"):
            sections.append("lease-telemetry")
        if ("index", "goldbach_leases_open_gap") in actual:
            sections.append("open-gap")
        if ("index", "goldbach_leases_direct_uid_time") in actual:
            sections.append("direct-uid-index")
        # Existing desks keep their exact historical inventory. Fresh dev creates
        # recovery challenges and none of the four retired tables. A partial loss
        # (e.g. just the replay table) must not be mistaken for a version upgrade.
        recovery = ("table", "consumed_recover_challenges") in actual
        historical = ("dynamic_routes", "dynamic_tasks", "dynamic_task_audit",
                      "goldbach_baseline_replays")
        fresh = recovery and not any(("table", t) in actual for t in historical)
        if not fresh:
            sections.extend(_history(name))
        if recovery:
            sections.append("recovery")
        # The legacy runtime provisions verdicts and both of its indexes lazily.
        # Only the reviewed, untouched opening-only desks may omit all three.
        unopened = (name in NEVER_INITIALIZED_VERDICTS and recovery
                    and ("table", "verdicts") not in actual)
        # One old desk lacks this non-unique lookup index.
        if fresh or name != "hash-collision-lab" or ("index", "accepted_lemma") in actual:
            sections.append("accepted_lemma")
    business = _expected(tuple(sections))
    if unopened:
        business = {key: entry for key, entry in business.items() if entry[0] != "verdicts"}
    incidental = name in SHARED_STORES and ("table", "goldbach_leases") in actual
    incidental_points = incidental and validate_points(conn)
    expected = ({**business, **_empty_desk_catalog(has_telemetry(conn, "goldbach_leases"), incidental_points)}
                if incidental else business)
    missing = sorted(expected.keys() - actual.keys())
    extra = sorted(actual.keys() - expected.keys())
    changed = sorted(key for key in actual.keys() & expected.keys() if actual[key] != expected[key])
    if missing or extra or changed:
        raise ValueError(
            f"{name} 源库结构不符，缺少 {missing}，多出 {extra}，定义不同 {changed}"
        )
    if unopened:
        for kind, table in business:
            if kind == "table" and table != "goldbach_task_openings":
                if conn.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone():
                    raise ValueError(f"{name} 缺少 verdicts 但 {table} 非空，不能认定未初始化")
    return _check_empty_desk(conn, name, business, incidental_points) if incidental else []
