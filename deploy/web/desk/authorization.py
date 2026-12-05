"""Identity checks and optional public peer hints on a signed CI authorization."""

if __package__ and __package__.startswith("deploy."):
    from ... import reductions
else:
    import reductions


def identity_mismatch(lease, body, expected_hash, gap, base_module, dry_run):
    if lease["statement_sha256"] != expected_hash:
        return "statement_mismatch"
    if (not dry_run or "kind" in body) and lease["kind"] != body.get("kind", "prove"):
        return "kind_mismatch"
    module = body.get("module")
    require_module = not dry_run and (
        lease["kind"] != "prove" or reductions.GENERATED_ID.fullmatch(gap) or module
    )
    if require_module or (dry_run and module is not None):
        if (lease["target_module"] or base_module) != module:
            return "module_mismatch"
    return None


def authorization_reply(conn, lease, catalogue, body):
    reply = {"authorized": True}
    if body.get("include_cut_peers") is not True or body.get("dry_run") or lease["kind"] != "prove":
        return 200, reply
    # Keep alternatives separate. These public module names are hints for a
    # joint-import check; the CI independently pins published sources.
    rows = conn.execute("""
        SELECT r.run, r.module, peer.child FROM cut_premises own
        JOIN reductions r ON r.run=own.run AND r.state='live'
        JOIN cut_premises peer ON peer.run=own.run
        WHERE own.child=? ORDER BY r.run,peer.position LIMIT 96
    """, (lease["gap"],))
    groups = {}
    for run, parent_module, child in rows:
        group = groups.setdefault(run, [parent_module])
        module = catalogue.get(child, {}).get("module")
        if child != lease["gap"] and module:
            group.append(module)
    if groups:
        reply["cut_peers"] = list(groups.values())
    return 200, reply
