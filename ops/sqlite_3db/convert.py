"""Map named columns from validated snapshots; never initialize the application."""
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from . import schema

CORE = "goldbach.sqlite3"
ACTIVITY = "activity.sqlite3"
GRAPH = "fact-graph.sqlite"
ACTIVITY_SOURCES = ("task-display", "page-views", "link-clicks")
EXTRA_CORE = ("contributor-links", "github-device", "actor-moderation")
DESTINATIONS = {**dict.fromkeys(("platform", *EXTRA_CORE, *schema.ALL_DESKS), CORE),
                **dict.fromkeys(ACTIVITY_SOURCES, ACTIVITY), "fact-graph": GRAPH}
AUX = {CORE: {"desk_sequences", "core_outbox"},
       ACTIVITY: {"op_receipts", "activity_outbox"}, GRAPH: set()}
EXPECTED = {CORE: 50, ACTIVITY: 8, GRAPH: 3}
DESK_KEYS = {"goldbach_leases": "rowid", "reward_pools": "id",
             "point_adjustments": "id", "additional_proofs": "id", "dynamic_task_audit": "seq"}
GLOBAL_KEYS = {"platform": {"actors": "id", "audit_log": "seq"},
               "actor-moderation": {"moderation_events": "id"},
               "task-display": {"task_display_leases": "lease_id", "display_heartbeat_credits": "id"}}

# Empty contracts for phase one. No consumers or retry jobs run during conversion.
OUTBOX = """
CREATE TABLE {name} (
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
CREATE INDEX {name}_pending ON {name}(next_retry_at,seq) WHERE processed_at IS NULL;
"""
RECEIPTS = """
CREATE TABLE op_receipts (
    op_id TEXT PRIMARY KEY NOT NULL,
    kind TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    result_json TEXT NOT NULL CHECK(json_valid(result_json)),
    created_at INTEGER NOT NULL
);
"""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def slug(name):
    if name in schema.ALL_DESKS:
        return "goldbach" if name == "verdicts" else name
    return None


def uri(path):
    return path.as_uri() + "?mode=ro&immutable=1"


def reader(path):
    return closing(sqlite3.connect(uri(path), uri=True))


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def fields(names):
    return ",".join(map(quote, names))


def tables(db):
    return [r[0] for r in db.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*' ORDER BY name")]


def columns(db, table):
    return [r[1] for r in db.execute(f"PRAGMA table_info({quote(table)})")]


def check(db, label):
    require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], f"{label} integrity_check 失败")
    require(db.execute("PRAGMA foreign_key_check").fetchone() is None, f"{label} 存在外键异常")
    return {"integrity_check": "ok", "foreign_key_violations": 0}


def mapping(source, name, table):
    dest = "desk_reductions" if slug(name) and table == "reductions" else table
    old = columns(source, table)
    new = old.copy()
    if table in ("device_starts", "goldbach_leases"):
        old.insert(0, "rowid")
        new.insert(0, "lease_seq" if table == "goldbach_leases" else "rowid")
    return dest, old, new


def sequences(db):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone():
        return {}
    result = {}
    for table, value in db.execute("SELECT name,seq FROM sqlite_sequence"):
        require(table not in result and type(value) is int and value >= 0, "sqlite_sequence 异常")
        result[table] = value
    return result


def expected_counts(records, *, points):
    counts = EXPECTED.copy()
    if points:
        counts[CORE] += len(schema.POINT_TABLES)
    else:
        require(not any(schema.has_points(records[name]['tables']) for name in schema.desk_names(records)),
                '目标库缺少积分表')
    if "mirrored_cdn_logos" in records["contributor-links"]["tables"]:
        counts[CORE] += 1
    if "desk_profiles" in records["platform"]["tables"]:
        counts[CORE] += 1
    if schema.has_hard_flags(records["platform"]["tables"]):
        counts[CORE] += len(schema.HARD_FLAG_TABLES)
    if schema.has_agent_exchange(records["platform"]["tables"]):
        counts[CORE] += len(schema.AGENT_EXCHANGE_TABLES)
    if schema.has_task_ratings(records["platform"]["tables"]):
        counts[CORE] += len(schema.TASK_RATING_TABLES)
    if schema.has_click_targets(records["link-clicks"]["tables"]):
        counts[ACTIVITY] += len(schema.CLICK_TARGETS)
    for table in ("account_views_daily", "client_views_daily"):
        if table in records["page-views"]["tables"]:
            counts[ACTIVITY] += 1
    return counts


def high_water(db, name):
    keys = DESK_KEYS if slug(name) else GLOBAL_KEYS.get(name, {})
    previous = sequences(db)
    present = set(tables(db))
    allowed = set(keys) & present
    if slug(name):
        allowed -= {"goldbach_leases", "reward_pools"}
    require(previous.keys() <= allowed, f"{name} 出现未知自增序列")
    result = {}
    for table, key in keys.items():
        highest = 0
        if table in present:
            highest = db.execute(f"SELECT coalesce(max({quote(key)}),0) FROM {quote(table)}").fetchone()[0]
        history = 0
        if table == "task_display_leases":
            history = db.execute("SELECT coalesce(max(lease_id),0) FROM display_heartbeat_credits").fetchone()[0]
        require(type(highest) is int and type(history) is int, f"{name}.{table} 编号类型异常")
        value = max(previous.get(table, 0), highest, history)
        require(value < 2**63 - 1, f"{name}.{table} 编号已耗尽")
        result[table] = dict(source_sequence=previous.get(table), maximum=highest,
                             history_maximum=history, last_id=value)
    return result


def set_sequence(db, table, value):
    db.execute("DELETE FROM sqlite_sequence WHERE name=?", (table,))
    db.execute("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)", (table, value))


def import_one(target, path, name, info):
    desk = slug(name)
    with reader(path) as source:
        if not desk:
            targets = name == "link-clicks" and schema.has_click_targets(tables(source))
            schema.create_empty(target, name, include_click_targets=targets,
                                include_account_views="account_views_daily" in info["tables"],
                                include_client_views="client_views_daily" in info["tables"],
                                include_mirrored_logos="mirrored_cdn_logos" in info["tables"])
        target.execute("ATTACH DATABASE ? AS old", (uri(path),))
        with target:
            for table in info["tables"]:
                dest, old, new = mapping(source, name, table)
                without_rowid = [col for col in new if col != "rowid"]
                required = set(without_rowid) | ({"desk"} if desk else set())
                actual = set(columns(target, dest))
                prefix_desk = desk is not None and table not in schema.POINT_TABLES
                if desk and table == "goldbach_leases":
                    required.update(schema.TELEMETRY_COLUMNS)
                require(actual == required, f"{name}.{table} 目标字段不匹配")
                # Legacy cuts were enumerated in insertion order. Preserve it across desks.
                order = " ORDER BY rowid" if desk and table == "cut_tasks" else ""
                target.execute(
                    f"INSERT INTO main.{quote(dest)} ({'desk,' if prefix_desk else ''}{fields(new)}) "
                    f"SELECT {'?,' if prefix_desk else ''}{fields(old)} FROM old.{quote(table)}{order}",
                    (desk,) if prefix_desk else ())
            for entity, record in info["sequences"].items():
                if desk:
                    target.execute("INSERT INTO desk_sequences(desk,entity,last_id) VALUES(?,?,?)",
                                   (desk, entity, record["last_id"]))
                else:
                    set_sequence(target, entity, record["last_id"])
        target.execute("DETACH DATABASE old")


def migrate_points(path):
    """Atomically upgrade an existing offline merged core, never a legacy desk."""
    path = Path(path).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        require({'desks', 'desk_sequences', 'core_outbox'} <= set(tables(db)), '不是合并核心库')
        if schema.validate_points(db):
            return False
        schema.create_points(db)
        return True


def migrate_agent_exchange(path):
    """Atomically install AI exchange tables onto an existing offline merged core."""
    path = Path(path).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        require({'desks', 'desk_sequences', 'core_outbox'} <= set(tables(db)), '不是合并核心库')
        if schema.validate_agent_exchange(db):
            return False
        schema.create_agent_exchange(db)
        return True


def migrate_leck_observation(path):
    path = Path(path).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        require({'desks', 'desk_sequences', 'core_outbox'} <= set(tables(db)), '不是合并核心库')
        if schema.validate_leck_observation(db):
            return False
        schema.create_leck_observation(db)
        return True


def migrate_task_ratings(path):
    """Atomically install task ratings table onto an existing offline merged core."""
    path = Path(path).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        require({'desks', 'desk_sequences', 'core_outbox'} <= set(tables(db)), '不是合并核心库')
        if schema.validate_task_ratings(db):
            return False
        schema.create_task_ratings(db)
        return True


def migrate_proofmesh(path):
    """Atomically install ProofMesh receiver tables onto an existing offline merged core."""
    path = Path(path).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        require({'desks', 'desk_sequences', 'core_outbox'} <= set(tables(db)), '不是合并核心库')
        if schema.validate_proofmesh(db):
            return False
        schema.create_proofmesh(db)
        return True


def build(paths, directory, records):
    with closing(sqlite3.connect(directory / CORE, uri=True)) as db:
        with reader(paths["platform"]) as platform:
            platform.backup(db)
        require(db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",),
                "核心目标库无法切换到单文件模式")
        db.execute("PRAGMA foreign_keys=ON")
        if not schema.has_telemetry(db, "submissions"):
            db.executescript(schema._sections()["submission-telemetry"])
        db.executescript(Path(__file__).with_name("desks.sql").read_text(encoding="utf-8"))
        db.executescript(OUTBOX.format(name="core_outbox"))
        with db:
            schema.create_points(db)
            for table, info in records["platform"]["sequences"].items():
                set_sequence(db, table, info["last_id"])
        for name in (*EXTRA_CORE, *schema.desk_names(paths)):
            import_one(db, paths[name], name, records[name])
        # Refresh inherited platform estimates only after all partitions and
        # indexes exist. Never run ANALYZE against an attached input or live DB.
        db.execute("PRAGMA analysis_limit=0")
        db.execute("ANALYZE main")
    # Apple's SQLite may leave a stale WAL index after switching an inherited
    # WAL header to DELETE. Only discard our private index after close, never a WAL.
    require(not (directory / (CORE + "-wal")).exists(), "核心目标库残留 WAL")
    (directory / (CORE + "-shm")).unlink(missing_ok=True)
    with closing(sqlite3.connect(directory / ACTIVITY, uri=True)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(RECEIPTS + OUTBOX.format(name="activity_outbox"))
        for name in ACTIVITY_SOURCES:
            import_one(db, paths[name], name, records[name])
    shutil.copyfile(paths["fact-graph"], directory / GRAPH)
