import json
import re
import sqlite3
import time
from contextlib import closing
from html import escape


PATH = "/internal/governance"
ROLES = {"viewer": {"view"}, "operator": {"view", "assign", "close"}}


def valid_uid(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value) is not None


class Governance:
    def __init__(self, db_path, config_path):
        self.db_path = db_path
        self.config_path = config_path

    def config(self):
        try:
            with self.config_path.open("rb") as file:
                raw = file.read(65537)
            if len(raw) > 65536:
                return {}
            config = json.loads(raw)
            if isinstance(config, dict):
                return config
        except (OSError, ValueError, RecursionError):
            pass
        return {}

    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=5)
        try:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS governance_roles (subject TEXT PRIMARY KEY, role TEXT NOT NULL
                    CHECK (role IN ('viewer', 'operator')));
                CREATE TABLE IF NOT EXISTS governance_paused_sources (source TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS governance_audit (id INTEGER PRIMARY KEY, actor TEXT NOT NULL,
                    action TEXT NOT NULL, target TEXT NOT NULL, previous TEXT NOT NULL, current TEXT NOT NULL,
                    reason TEXT NOT NULL, created_at INTEGER NOT NULL);
            """)
        except sqlite3.Error:
            db.close()
            raise
        return db

    @staticmethod
    def members(config, key):
        values = config.get(key)
        return {uid for uid in values if valid_uid(uid)} if isinstance(values, list) else set()

    @staticmethod
    def approved_sources(config, now):
        sources = config.get("sources")
        if not isinstance(sources, dict):
            return {}
        return {key: item for key, item in sources.items()
                if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,79}", key) and isinstance(item, dict)
                and type(item.get("expires")) is int and item["expires"] > now
                and all(isinstance(item.get(field), str) and 0 < len(item[field].strip()) <= 300
                        for field in ("scope", "approved_by"))}

    def permissions(self, subject):
        config = self.config()
        managers = self.members(config, "administrators")
        stewards = self.members(config, "data_stewards")
        if not valid_uid(subject) or not (managers or stewards):
            return set()
        with closing(self.connect()) as db:
            row = db.execute("SELECT role FROM governance_roles WHERE subject=?", (subject,)).fetchone()
        return (ROLES.get(row[0], set()) if row and managers else set()) | (
            {"manage_access"} if subject in managers else set()) | ({"dispose_data"} if subject in stewards else set())

    def source_enabled(self, source):
        if not isinstance(source, str) or source not in self.approved_sources(self.config(), int(time.time())):
            return False
        with closing(self.connect()) as db:
            return db.execute("SELECT 1 FROM governance_paused_sources WHERE source=?", (source,)).fetchone() is None

    def change(self, actor, action, target, role, reason):
        config = self.config()
        if not valid_uid(actor) or actor not in self.members(config, "administrators"):
            return 403
        if not all(isinstance(value, str) for value in (action, target, role, reason)) or not 1 <= len(reason.strip()) <= 500:
            return 400
        now = int(time.time())
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if action in ("grant", "revoke"):
                if not valid_uid(target) or (action == "grant" and role not in ROLES):
                    return 400
                row = db.execute("SELECT role FROM governance_roles WHERE subject=?", (target,)).fetchone()
                previous = row[0] if row else ""
                current = role if action == "grant" else ""
                if current:
                    db.execute("INSERT INTO governance_roles VALUES (?,?) ON CONFLICT(subject) DO UPDATE SET role=excluded.role",
                               (target, current))
                else:
                    db.execute("DELETE FROM governance_roles WHERE subject=?", (target,))
            elif action in ("pause", "resume"):
                if target not in self.approved_sources(config, now):
                    return 404
                paused = db.execute("SELECT 1 FROM governance_paused_sources WHERE source=?", (target,)).fetchone()
                previous = "paused" if paused else "enabled"
                current = "paused" if action == "pause" else "enabled"
                if action == "pause":
                    db.execute("INSERT OR IGNORE INTO governance_paused_sources VALUES (?)", (target,))
                else:
                    db.execute("DELETE FROM governance_paused_sources WHERE source=?", (target,))
            else:
                return 400
            if previous != current:
                db.execute("INSERT INTO governance_audit(actor,action,target,previous,current,reason,created_at) VALUES (?,?,?,?,?,?,?)",
                           (actor, action, target, previous, current, reason.strip(), now))
        return 200

    def dashboard(self, permissions, csrf):
        labels = {"view": "查看线索", "assign": "指派", "close": "结案", "manage_access": "管理授权",
                  "dispose_data": "数据处置（仅权限登记）"}
        content = '<p>当前权限：' + '、'.join(labels[key] for key in labels if key in permissions) + '</p>'
        content += '<p>本页面只管理权限与获批来源，不读取群聊，也不存储或删除线索证据。</p>'
        if "manage_access" not in permissions:
            return content
        form = (f'<form method="post" action="{PATH}"><input type="hidden" name="csrf" '
                f'value="{escape(csrf, quote=True)}">')
        reason = '<label>理由 <input name="reason" required maxlength="500"></label>'
        with closing(self.connect()) as db:
            roles = db.execute("SELECT subject,role FROM governance_roles ORDER BY subject").fetchall()
            paused = {row[0] for row in db.execute("SELECT source FROM governance_paused_sources")}
        content += '<h2>治理角色</h2><ul>' + ''.join(f'<li>{escape(uid)}：{escape(role)}</li>' for uid, role in roles) + '</ul>'
        content += (form + '<label>知乎数字 UID <input name="target" required maxlength="20"></label>'
                    '<label>角色 <select name="role"><option value="viewer">查看者</option>'
                    '<option value="operator">治理处理者</option></select></label>' + reason +
                    '<button name="action" value="grant">授予或更新</button> '
                    '<button name="action" value="revoke">撤销</button></form><h2>已获批 MCP 来源</h2>')
        for source, approval in sorted(self.approved_sources(self.config(), int(time.time())).items()):
            action, label = ("resume", "恢复") if source in paused else ("pause", "暂停")
            content += (form + f'<input type="hidden" name="target" value="{escape(source, quote=True)}">'
                        f'<p>{escape(source)} · {escape(approval["scope"])} · {escape(approval["approved_by"])}</p>' +
                        reason + f'<button name="action" value="{action}">{label}</button></form>')
        return content
