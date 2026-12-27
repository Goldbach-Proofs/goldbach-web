"""Deterministic five-dimensional battle rating and card rarity engine.

Calibrated to the `v1.1-calibrated-five-dimensions` rubric from
`little-cabbage-bag/goldbach-battle-ratings`:

- M (Mathematical difficulty, 0–100): statement length, math symbol density,
  and advanced notation.
- L (Lean formalization burden, 0–100): derived from M together with route/
  program formalization lexicon, approved ultra-hard flags, and challenge flags.
- I (Research impact, 0–100): core/goal route position, frontier tracks, and
  route-graph / reverse-dependency fan-out.
- E (Verification maturity, 0–100): proved/refuted/resolved (100), open
  (20 base, +20 with latest run evidence, +15 with public ratings), closed (10/40).
- T (Near-term tractability, 0–100): `clamp(base - 0.55*M - 0.25*L - penalty)`,
  where `base` is 105 for open tasks and 120 otherwise, and `penalty` is 15 for
  either an approved ultra-hard flag or challenge-only flag (25 when both apply).

Aggregate battle power:
    P = round(0.24*M + 0.22*L + 0.20*I + 0.18*T + 0.16*E)

Rarity bands:
    UR  : P >= 67
    SSR : 61 <= P < 67
    SR  : 53 <= P < 61
    R   : 42 <= P < 53
    N   : P < 42

For `open` tasks, `rarity` and `power` report the projected card unlocked upon
proving the task (`E = 100`, proved `T`) so contributors choosing a task see the
exact card tier they will earn on their share card, while `live_rarity`,
`live_power`, and `dims` retain the unprojected live state (`projected = True`).
For `proved`, `refuted`, `resolved`, and `closed` tasks, `rarity == live_rarity`
and `power == live_power` (`projected = False`).
"""

from __future__ import annotations

from collections import defaultdict
import re
from typing import Any, Iterable

RULE_VERSION = "v1.1-calibrated-five-dimensions"
ENDPOINT = "L-goldbach-binary-pointwise-positivity"

RARITY_ORDER: tuple[str, ...] = ("UR", "SSR", "SR", "R", "N")
RARITY_RANK: dict[str, int] = {tier: idx for idx, tier in enumerate(reversed(RARITY_ORDER))}
VALID_RARITIES: frozenset[str] = frozenset(RARITY_ORDER)

# Math operators, relations, delimiters, and set/logic glyphs contributing to M.
_OP_RE = re.compile(
    r"[=<>≤≥≠∈∉∀∃∑∏∫∞±÷√∂∇∩∪⊂⊃⊆⊇→⇒↔∧∨¬≈≡∝∣∤∥⊥^_\[\]/{}()+\-*−]"
)
# Disjoint advanced mathematical / Lean type-level notation contributing to M.
_ADV_RE = re.compile(
    r"[ℕℤℚℝℂ]|(?:\b(?:log|exp|sin|cos|lim|sup|inf|gcd|lcm|Fin|ZMod|"
    r"MvPolynomial|DirichletCharacter|ContDiff|Measure)\b)"
)
# Analytic / heavy-formalization route and program keywords contributing +5 to L.
_LEXICON_RE = re.compile(
    r"(?:frontier|grh|\brh\b|spectral|dispersion|analytic|sieve|minor|circle|"
    r"zero|kloosterman|hecke|perron|bilinear|algebraic|buchstab|linnik|dyadic|"
    r"type2|exponential|maass|progressions|residue|prime-gaps|smooth|truncation)",
    re.I,
)


def _clamp100(value: float) -> int:
    return max(0, min(100, int(round(value))))


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _iter_str_ids(raw: Any) -> Iterable[str]:
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return ()
    return (item for item in raw if isinstance(item, str) and item)


def rarity_for_power(power: int) -> str:
    if power >= 67:
        return "UR"
    if power >= 61:
        return "SSR"
    if power >= 53:
        return "SR"
    if power >= 42:
        return "R"
    return "N"


def normalize_rarity_filter(raw: Any) -> str:
    """Validate and normalize a rarity query parameter ('all' or 'UR'..'N')."""
    text = str(raw or "all").strip()
    if not text or text.lower() == "all":
        return "all"
    upper = text.upper()
    if upper not in VALID_RARITIES:
        raise ValueError(f"invalid rarity filter: {raw!r}")
    return upper


def _extract_primary_text(task: dict[str, Any]) -> str:
    plain = task.get("plain_statement")
    if isinstance(plain, dict):
        zh = str(plain.get("zh") or "").strip()
        if zh:
            return zh
        en = str(plain.get("en") or "").strip()
        if en:
            return en
    zh = str(task.get("plain_zh") or "").strip()
    if zh:
        return zh
    en = str(task.get("plain_en") or "").strip()
    if en:
        return en
    brief = task.get("brief")
    if isinstance(brief, dict):
        bzh = str(brief.get("zh") or "").strip()
        if bzh:
            return bzh
        ben = str(brief.get("en") or "").strip()
        if ben:
            return ben
    elif isinstance(brief, str) and brief.strip():
        return brief.strip()
    return str(task.get("statement") or "").strip()


def _has_approved_hard_flag(raw_flag: Any) -> bool:
    if isinstance(raw_flag, bool):
        return raw_flag
    if isinstance(raw_flag, dict):
        status = str(raw_flag.get("status") or "").strip().lower()
        if status:
            return status == "approved"
        return "pending_review" in raw_flag and raw_flag["pending_review"] is False
    return False


def _infer_status(task: dict[str, Any], *, force_status: str | None = None) -> tuple[str, bool]:
    """Return `(canonical_status, is_resolved)`."""
    if force_status:
        st = str(force_status).strip().lower()
        return st, st in ("proved", "refuted")
    explicit = str(task.get("status") or "").strip().lower()
    resolved = bool(task.get("resolved") or task.get("proved") or task.get("assembly"))
    ref = task.get("refutation")
    refuted = isinstance(ref, dict) and ref.get("status") == "verified"
    if refuted:
        return "refuted", True
    if resolved:
        return ("refuted" if explicit == "refuted" else "proved"), True
    if explicit in ("proved", "refuted", "closed", "open"):
        return explicit, explicit in ("proved", "refuted")
    if task.get("claims_closed"):
        return "closed", False
    return "open", False


def _rating_count(task: dict[str, Any]) -> int:
    if "rating_count" in task and task["rating_count"] is not None:
        return max(0, _safe_int(task["rating_count"], 0))
    summary = task.get("rating_summary")
    if isinstance(summary, dict):
        return max(0, _safe_int(summary.get("rating_count"), 0))
    return 0


def _compute_impact(
    task: dict[str, Any],
    *,
    desk_slug: str,
    route_degree: int = 0,
    dependents_count: int = 0,
) -> int:
    tid = str(task.get("id") or task.get("task_id") or "")
    desk = str(desk_slug or task.get("desk") or "").strip().lower()
    route_id = str(task.get("route_id") or "").strip()
    track = str(task.get("track") or "").strip()
    program = str(task.get("program") or "").strip()
    role = str(task.get("role") or "lemma").strip().lower()

    if desk == "goldbach":
        if tid == ENDPOINT:
            return 90
        if not track and route_id in ("", "default", "unclassified"):
            return 95

    frontier_bonus = 5 if "frontier" in f"{route_id} {program} {track}".lower() else 0
    steps = max(0, _safe_int(route_degree, 0))
    if steps == 0:
        rev = max(0, _safe_int(dependents_count, 0), _safe_int(task.get("blocking_count"), 0))
        if rev > 0:
            steps = min(5, rev)
        elif role == "endpoint":
            steps = 2
    return min(100, 65 + frontier_bonus + 3 * min(5, steps))


def to_proved_rating(rating: dict[str, Any], task: dict[str, Any] | None = None) -> dict[str, Any]:
    """Convert a projected open rating to its exact self-consistent proved form."""
    if not rating.get("projected"):
        return rating
    dims = dict(rating.get("dims") or {})
    m = max(0, min(100, _safe_int(dims.get("M"), 0)))
    l = max(0, min(100, _safe_int(dims.get("L"), 0)))
    impact = max(0, min(100, _safe_int(dims.get("I"), 65)))
    hard = _has_approved_hard_flag(task.get("hard_flag")) if isinstance(task, dict) else False
    challenge = bool(task.get("challenge_only")) if isinstance(task, dict) else False
    pen = 25 if (hard and challenge) else (15 if (hard or challenge) else 0)
    t_proved = _clamp100(120.0 - 0.55 * m - 0.25 * l - pen)
    power = _clamp100(0.24 * m + 0.22 * l + 0.20 * impact + 0.18 * t_proved + 0.16 * 100)
    explicit_rarity = str(rating.get("rarity") or "").strip().upper()
    rarity = explicit_rarity if explicit_rarity in ("EX", "C") else rarity_for_power(power)
    dims["E"] = 100
    dims["T"] = t_proved
    return {
        **rating,
        "rarity": rarity,
        "power": power,
        "live_rarity": rarity,
        "live_power": power,
        "projected": False,
        "dims": dims,
    }


def rate_task(
    task: dict[str, Any],
    *,
    desk_slug: str = "",
    route_degree: int = 0,
    dependents_count: int = 0,
    force_status: str | None = None,
) -> dict[str, Any]:
    """Compute a deterministic five-dimensional battle rating for a single task."""
    txt = _extract_primary_text(task)
    base_len = min(35.0, len(txt) * 35.0 / 600.0)
    raw_sym = len(_OP_RE.findall(txt)) * 0.85 + len(_ADV_RE.findall(txt)) * 1.2
    sym_score = raw_sym if raw_sym <= 24.0 else 24.0 + (raw_sym - 24.0) * 0.08
    m_raw = min(100.0, base_len + min(65.0, sym_score))
    m = _clamp100(m_raw)

    hard = _has_approved_hard_flag(task.get("hard_flag"))
    challenge = bool(task.get("challenge_only"))
    route_text = " ".join(
        str(task.get(k) or "") for k in ("route_id", "program", "track")
    )
    lex_bonus = 5 if _LEXICON_RE.search(route_text) else 0
    l_raw = 0.55 * m_raw + lex_bonus + (15 if hard else 0) + (10 if challenge else 0)
    l = _clamp100(l_raw)

    impact = _compute_impact(
        task,
        desk_slug=desk_slug,
        route_degree=route_degree,
        dependents_count=dependents_count,
    )

    status, resolved = _infer_status(task, force_status=force_status)
    has_latest = bool(task.get("latest") or task.get("canonical_submission_id") or task.get("resolved_module"))
    rc = _rating_count(task)

    if status in ("proved", "refuted") or resolved:
        e_live = 100
    elif status == "open":
        e_live = min(55, 20 + (20 if has_latest else 0) + (15 if rc > 0 else 0))
    else:
        e_live = 40 if has_latest else 10

    pen = 25 if (hard and challenge) else (15 if (hard or challenge) else 0)
    t_proved = _clamp100(120.0 - 0.55 * m - 0.25 * l - pen)
    t_live = _clamp100((105.0 if status == "open" else 120.0) - 0.55 * m - 0.25 * l - pen)

    live_power = _clamp100(
        0.24 * m + 0.22 * l + 0.20 * impact + 0.18 * t_live + 0.16 * e_live
    )
    live_rarity = rarity_for_power(live_power)

    if status == "open":
        card_power = _clamp100(
            0.24 * m + 0.22 * l + 0.20 * impact + 0.18 * t_proved + 0.16 * 100
        )
        card_rarity = rarity_for_power(card_power)
        projected = True
    else:
        card_power = live_power
        card_rarity = live_rarity
        projected = False

    return {
        "rarity": card_rarity,
        "power": card_power,
        "live_rarity": live_rarity,
        "live_power": live_power,
        "projected": projected,
        "dims": {
            "M": m,
            "L": l,
            "I": impact,
            "E": e_live,
            "T": t_live,
        },
        "rule_version": RULE_VERSION,
    }


def _route_key_for_gap(gap: dict[str, Any]) -> str:
    rid = str(gap.get("route_id") or "").strip()
    if rid and rid != "unclassified":
        return rid
    return str(gap.get("track") or gap.get("program") or "default").strip() or "default"


def desk_battle_topology(
    gap_route: dict[str, str], dependencies: dict[str, Iterable[str]],
    tracks: Iterable[dict[str, Any]] | None = None,
) -> tuple[dict[str, int], dict[str, int]]:
    """Return route degrees and reverse dependency counts for one visible desk."""

    route_neighbors: dict[str, set[str]] = defaultdict(set)
    if tracks:
        for tr in tracks:
            if not isinstance(tr, dict):
                continue
            tid = str(tr.get("id") or "").strip()
            if not tid:
                continue
            for key in ("feeds", "upstream"):
                for peer in tr.get(key) or ():
                    p = str(peer or "").strip()
                    if p and p != tid:
                        route_neighbors[tid].add(p)
                        route_neighbors[p].add(tid)

    rev_deps: dict[str, int] = defaultdict(int)
    for gid, parents in dependencies.items():
        g_route = gap_route.get(gid, "")
        for parent in set(parents):
            if not parent or parent == gid:
                continue
            rev_deps[parent] += 1
            p_route = gap_route.get(parent)
            if p_route and g_route and p_route != g_route:
                route_neighbors[p_route].add(g_route)
                route_neighbors[g_route].add(p_route)

    return {key: len(peers) for key, peers in route_neighbors.items()}, rev_deps


def rate_desk_task(
    gap: dict[str, Any], desk_slug: str, topology: tuple[dict[str, int], dict[str, int]],
) -> dict[str, Any]:
    degrees, rev_deps = topology
    track = str(gap.get("track") or "").strip()
    return rate_task(
        gap,
        desk_slug=desk_slug,
        route_degree=max(degrees.get(_route_key_for_gap(gap), 0), degrees.get(track, 0)),
        dependents_count=rev_deps.get(str(gap.get("id") or gap.get("task_id") or ""), 0),
    )


def attach_desk_battle_ratings(
    gaps: list[dict[str, Any]],
    *,
    desk_slug: str,
    tracks: Iterable[dict[str, Any]] | None = None,
) -> None:
    """Compute and attach `battle_rating` to every task dict in a desk in O(N)."""
    gap_route = {}
    dependencies = {}
    for gap in gaps:
        gid = str(gap.get("id") or gap.get("task_id") or "")
        if gid:
            gap_route[gid] = _route_key_for_gap(gap)
        parents = set(_iter_str_ids(gap.get("depends_on")))
        for sr in gap.get("static_reductions") or ():
            if isinstance(sr, dict):
                parents.update(_iter_str_ids(sr.get("inputs")))
        for cut in gap.get("cuts") or ():
            if isinstance(cut, dict) and cut.get("status") in ("live", "completed"):
                parents.update(_iter_str_ids(cut.get("children")))
        if parents:
            dependencies[gid] = parents
    topology = desk_battle_topology(gap_route, dependencies, tracks)
    for gap in gaps:
        gap["battle_rating"] = rate_desk_task(gap, desk_slug, topology)


def summarize_cards(ratings: Iterable[dict[str, Any] | str]) -> dict[str, Any]:
    """Summarize a contributor's unlocked cards across all credited proofs."""
    counts = {tier: 0 for tier in RARITY_ORDER}
    total = 0
    highest_rarity: str | None = None
    highest_power = 0

    for item in ratings:
        if isinstance(item, str):
            rarity = item.strip().upper()
            power = 0
        elif isinstance(item, dict):
            rarity = str(item.get("rarity") or "").strip().upper()
            power = max(0, _safe_int(item.get("power"), 0))
        else:
            continue
        if rarity not in VALID_RARITIES:
            continue
        counts[rarity] += 1
        total += 1
        if power > highest_power:
            highest_power = power
        if highest_rarity is None or RARITY_RANK[rarity] > RARITY_RANK[highest_rarity]:
            highest_rarity = rarity

    return {
        "counts": counts,
        "total": total,
        "highest_rarity": highest_rarity,
        "highest_power": highest_power if total else None,
        "rule_version": RULE_VERSION,
    }
