"""Fact Graph static SQLite materialization and bounded subgraph query helpers."""
from collections import Counter, deque
from contextlib import closing
import datetime
from pathlib import Path
import sqlite3
from threading import Lock

from .dep_overlay import apply_dependency_overlay


def _iter_catalogues(gaps_doc, problems_doc):
    yield "goldbach", gaps_doc if isinstance(gaps_doc, dict) else {}
    if isinstance(problems_doc, dict):
        for slug, desk in problems_doc.items():
            if isinstance(slug, str) and isinstance(desk, dict):
                yield slug, desk


def _extract_graph_data(desk_gap_pairs):
    """Build normalized graph nodes, edges, degree tables, and connected set from (slug, gaps) pairs."""
    nodes = {}
    edges = set()
    for slug, gaps_iter in desk_gap_pairs:
        for gap in gaps_iter:
            if not isinstance(gap, dict):
                continue
            gid = gap.get("id")
            if not isinstance(gid, str) or not gid.strip():
                continue
            plain = gap.get("plain_statement") if isinstance(gap.get("plain_statement"), dict) else {}
            nodes[gid] = {
                "id": gid,
                "desk": slug,
                "role": str(gap.get("role") or ""),
                "track": str(gap.get("track") or ""),
                "file_path": str(gap.get("file") or ""),
                "proved_static": 1 if gap.get("proved") else 0,
                "answer_review": 1 if gap.get("answer_review") else 0,
                "claims_closed": 1 if gap.get("claims_closed") else 0,
                "plain_zh": str(plain.get("zh") or "")[:300],
                "plain_en": str(plain.get("en") or "")[:300],
            }
            for dep in gap.get("depends_on") or ():
                if isinstance(dep, str) and dep.strip() and dep != gid:
                    edges.add((dep, gid, "depends_on"))
            for cut in gap.get("cuts") or ():
                if isinstance(cut, dict):
                    for child in cut.get("children") or ():
                        if isinstance(child, str) and child.strip() and child != gid:
                            edges.add((child, gid, "cut"))
            for sr in gap.get("static_reductions") or ():
                if isinstance(sr, dict):
                    for inp in sr.get("inputs") or ():
                        if isinstance(inp, str) and inp.strip() and inp != gid:
                            edges.add((inp, gid, "static_reduction"))
                    bridge = sr.get("bridge")
                    if not sr.get("bridge_verified") and isinstance(bridge, str) and bridge.strip() and bridge != gid:
                        edges.add((bridge, gid, "static_reduction"))

    edges = {(src, dst, kind) for src, dst, kind in edges if src in nodes and dst in nodes}
    in_deg = Counter()
    out_deg = Counter()
    connected = set()
    for src, dst, _ in edges:
        out_deg[src] += 1
        in_deg[dst] += 1
        connected.add(src)
        connected.add(dst)
    return nodes, edges, in_deg, out_deg, connected


def build_fact_graph_db(db_path: Path, gaps_doc, problems_doc, verified_imports=None, overlay=None):
    """Materialize a read-only SQLite Fact Graph index inside a data snapshot."""
    if overlay is not None:
        gaps_doc, problems_doc = apply_dependency_overlay(gaps_doc, problems_doc, overlay)
    nodes, edges, in_deg, out_deg, connected = _extract_graph_data(
        (slug, doc.get("gaps", ())) for slug, doc in _iter_catalogues(gaps_doc, problems_doc)
    )

    if db_path.exists():
        db_path.unlink()
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.executescript("""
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
            CREATE INDEX idx_nodes_desk ON nodes(desk);
            CREATE INDEX idx_nodes_out ON nodes(out_degree DESC, id ASC);
            CREATE INDEX idx_edges_src ON edges(src);
            CREATE INDEX idx_edges_dst ON edges(dst);
        """)
        conn.executemany(
            "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    n["id"], n["desk"], n["role"], n["track"], n["file_path"],
                    n["proved_static"], n["answer_review"], n["claims_closed"],
                    in_deg[n["id"]], out_deg[n["id"]], n["plain_zh"], n["plain_en"],
                )
                for n in nodes.values()
            ],
        )
        conn.executemany("INSERT INTO edges VALUES (?, ?, ?)", sorted(edges))
        meta_rows = {
            "built_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "node_count": str(len(nodes)),
            "edge_count": str(len(edges)),
            "connected_nodes": str(len(connected)),
            "isolated_nodes": str(max(0, len(nodes) - len(connected))),
            "static_reduction_edges": str(sum(1 for _, _, kind in edges if kind == "static_reduction")),
            "verified_imports_count": str(len(verified_imports) if isinstance(verified_imports, dict) else 0),
        }
        conn.executemany("INSERT INTO meta VALUES (?, ?)", list(meta_rows.items()))
        conn.commit()
    return meta_rows


def _row_to_node(row, live_overlay=None):
    node = {
        "id": row[0],
        "desk": row[1],
        "role": row[2],
        "track": row[3],
        "file": row[4],
        "proved": bool(row[5]),
        "answer_review": bool(row[6]),
        "claims_closed": bool(row[7]),
        "in_degree": row[8],
        "out_degree": row[9],
        "plain_statement": {"zh": row[10], "en": row[11]},
    }
    if live_overlay:
        extra = live_overlay(node["id"], node["desk"])
        if extra:
            node.update(extra)
    return node


def query_graph_summary(db_path: Path, desk=None, limit=20, live_overlay=None):
    """Return high-level Fact Graph statistics and top hub nodes (read-only)."""
    uri = db_path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        if desk:
            total = conn.execute("SELECT COUNT(*) FROM nodes WHERE desk = ?", (desk,)).fetchone()[0]
            connected = conn.execute(
                "SELECT COUNT(*) FROM nodes WHERE desk = ? AND (in_degree > 0 OR out_degree > 0)",
                (desk,),
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT * FROM nodes WHERE desk = ? ORDER BY out_degree DESC, in_degree DESC, id ASC LIMIT ?",
                (desk, limit),
            ).fetchall()
        else:
            total = int(meta.get("node_count", "0"))
            connected = int(meta.get("connected_nodes", "0"))
            rows = conn.execute(
                "SELECT * FROM nodes ORDER BY out_degree DESC, in_degree DESC, id ASC LIMIT ?",
                (limit,),
            ).fetchall()
        desks = [
            {"desk": r[0], "nodes": r[1], "connected": r[2]}
            for r in conn.execute(
                "SELECT desk, COUNT(*), SUM(CASE WHEN in_degree>0 OR out_degree>0 THEN 1 ELSE 0 END) "
                "FROM nodes GROUP BY desk ORDER BY COUNT(*) DESC"
            ).fetchall()
        ]
    return {
        "schema": "fact-graph/v1",
        "desk": desk,
        "stats": {
            "built_at": meta.get("built_at"),
            "node_count": total,
            "edge_count": int(meta.get("edge_count", "0")),
            "connected_nodes": connected,
            "isolated_nodes": max(0, total - connected),
            "static_reduction_edges": int(meta.get("static_reduction_edges", "0")),
            "verified_imports_count": int(meta.get("verified_imports_count", "0")),
        },
        "desks": desks,
        "hubs": [_row_to_node(r, live_overlay) for r in rows],
    }


def query_subgraph(db_path: Path, root_id: str, depth: int = 2, limit: int = 80, live_overlay=None):
    """Return a bounded k-hop dependency neighborhood around root_id with optional live state overlay."""
    depth = max(1, min(int(depth), 3))
    limit = max(1, min(int(limit), 200))
    uri = db_path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        root_row = conn.execute("SELECT * FROM nodes WHERE id = ?", (root_id,)).fetchone()
        if root_row is None:
            return None
        visited = {root_id: 0}
        queue = deque([(root_id, 0)])
        collected_edges = set()
        while queue and len(visited) < limit:
            cur, dist = queue.popleft()
            if dist >= depth:
                continue
            out_rows = conn.execute("SELECT src, dst, kind FROM edges WHERE src = ?", (cur,)).fetchall()
            in_rows = conn.execute("SELECT src, dst, kind FROM edges WHERE dst = ?", (cur,)).fetchall()
            for src, dst, kind in out_rows + in_rows:
                neighbor = dst if src == cur else src
                if neighbor not in visited:
                    if len(visited) >= limit:
                        continue
                    visited[neighbor] = dist + 1
                    queue.append((neighbor, dist + 1))
                if src in visited and dst in visited:
                    collected_edges.add((src, dst, kind))
        placeholders = ",".join("?" for _ in visited)
        rows = conn.execute(
            f"SELECT * FROM nodes WHERE id IN ({placeholders})",
            tuple(visited.keys()),
        ).fetchall()
    node_list = []
    for row in rows:
        item = _row_to_node(row, live_overlay)
        item["hop"] = visited.get(item["id"], 0)
        node_list.append(item)
    node_list.sort(key=lambda n: (n["hop"], -n["out_degree"], n["id"]))
    return {
        "schema": "fact-graph/v1",
        "root": root_id,
        "depth": depth,
        "truncated": len(visited) >= limit,
        "nodes": node_list,
        "edges": [{"src": s, "dst": d, "kind": k} for s, d, k in sorted(collected_edges)],
    }


class LiveGraphCache:
    """One immutable graph per site generation, shared by summary and neighborhood reads."""

    def __init__(self, baseline_imports=0):
        self._baseline_imports = baseline_imports
        self._lock = Lock()
        self._key = self._index = None

    def get(self, desks, generations):
        if not desks:
            return None
        # Build only from the in-memory catalogue. Never hold this lock while
        # reading SQL, consulting live overlays or writing to the client.
        with self._lock:
            view = dict(desks)
            key = tuple((slug, d, len(d.gaps), generations.get(d, 0)) for slug, d in view.items())
            if key != self._key:
                self._index = build_live_graph_index(view, self._baseline_imports)
                self._key = key
            return self._index


def build_live_graph_index(desks, verified_imports_count=0):
    """Build an in-memory Fact Graph index from live DESKS (static overlay + dynamic tasks + moved desks)."""
    nodes, edges, in_deg, out_deg, connected = _extract_graph_data(
        (slug, (getattr(desk_obj, "gaps", None) or {}).values())
        for slug, desk_obj in (desks or {}).items()
    )
    out_edges = {}
    in_edges = {}
    for src, dst, kind in sorted(edges):
        out_edges.setdefault(src, []).append((src, dst, kind))
        in_edges.setdefault(dst, []).append((src, dst, kind))

    node_rows = {}
    desk_counts = Counter()
    desk_connected = Counter()
    for gid, n in nodes.items():
        ind = in_deg[gid]
        outd = out_deg[gid]
        desk_counts[n["desk"]] += 1
        if ind > 0 or outd > 0:
            desk_connected[n["desk"]] += 1
        node_rows[gid] = (
            gid, n["desk"], n["role"], n["track"], n["file_path"],
            n["proved_static"], n["answer_review"], n["claims_closed"],
            ind, outd, n["plain_zh"], n["plain_en"],
        )

    return {
        "built_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "rankings": {},
        "ranking_lock": Lock(),
        "nodes": node_rows,
        "out_edges": out_edges,
        "in_edges": in_edges,
        "edge_count": len(edges),
        "connected_nodes": len(connected),
        "static_reduction_edges": sum(1 for _, _, kind in edges if kind == "static_reduction"),
        "verified_imports_count": int(verified_imports_count or 0),
        "desks": [
            {"desk": slug, "nodes": count, "connected": desk_connected[slug]}
            for slug, count in sorted(desk_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
    }


def _ranked_hubs(index, desk):
    # Subgraphs never need a sort. Cache only real desks and the global order,
    # and keep live claim counts out of these shared rows.
    connected = index["connected_nodes"]
    if desk:
        connected = next((d["connected"] for d in index["desks"] if d["desk"] == desk), None)
        if connected is None:
            return (), 0
    rankings = index["rankings"]
    with index["ranking_lock"]:
        if desk not in rankings:
            nodes = index["nodes"].values()
            rows = (r for r in nodes if r[1] == desk) if desk else nodes
            rankings[desk] = sorted(rows, key=lambda r: (-r[9], -r[8], r[0]))
        return rankings[desk], connected


def query_live_graph_summary(index, desk=None, limit=20, live_overlay=None):
    """Query high-level Fact Graph statistics and top hubs from a live in-memory graph index."""
    rows, connected = _ranked_hubs(index, desk or None)
    total = len(rows)
    return {
        "schema": "fact-graph/v1",
        "desk": desk,
        "stats": {
            "built_at": index["built_at"],
            "node_count": total,
            "edge_count": index["edge_count"],
            "connected_nodes": connected,
            "isolated_nodes": max(0, total - connected),
            "static_reduction_edges": index["static_reduction_edges"],
            "verified_imports_count": index["verified_imports_count"],
        },
        "desks": [row.copy() for row in index["desks"]],
        "hubs": [_row_to_node(r, live_overlay) for r in rows[:limit]],
    }


def query_live_subgraph(index, root_id: str, depth: int = 2, limit: int = 80, live_overlay=None):
    """Query a bounded k-hop dependency neighborhood around root_id from a live in-memory graph index."""
    depth = max(1, min(int(depth), 3))
    limit = max(1, min(int(limit), 200))
    nodes = index["nodes"]
    if root_id not in nodes:
        return None
    out_edges = index["out_edges"]
    in_edges = index["in_edges"]
    visited = {root_id: 0}
    queue = deque([(root_id, 0)])
    collected_edges = set()
    while queue and len(visited) < limit:
        cur, dist = queue.popleft()
        if dist >= depth:
            continue
        for src, dst, kind in (*out_edges.get(cur, ()), *in_edges.get(cur, ())):
            neighbor = dst if src == cur else src
            if neighbor not in visited:
                if len(visited) >= limit:
                    continue
                visited[neighbor] = dist + 1
                queue.append((neighbor, dist + 1))
            if src in visited and dst in visited:
                collected_edges.add((src, dst, kind))
    node_list = []
    for nid in visited:
        item = _row_to_node(nodes[nid], live_overlay)
        item["hop"] = visited[nid]
        node_list.append(item)
    node_list.sort(key=lambda n: (n["hop"], -n["out_degree"], n["id"]))
    return {
        "schema": "fact-graph/v1",
        "root": root_id,
        "depth": depth,
        "truncated": len(visited) >= limit,
        "nodes": node_list,
        "edges": [{"src": s, "dst": d, "kind": k} for s, d, k in sorted(collected_edges)],
    }
