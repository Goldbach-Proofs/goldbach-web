"""Only v4 is active. Keep historical citations off the desk's reading list."""

PAPER = {"id": "2612.0205v4", "url": "https://jihaoliu.org/abs/2612.0205v4/",
         "title": "Global Langlands reciprocity and functoriality over function fields"}
MOVING_URL = "https://jihaoliu.org/abs/2612.0205/"
HISTORY = {f"2612.0205v{v}": f"https://jihaoliu.org/abs/2612.0205v{v}/" for v in (1, 2, 3)}


def reference(view):
    """Pin legacy links without rewriting the registered goal or citation."""
    for paper_id, url in HISTORY.items():
        if view["source"] == url or (view["source"] == MOVING_URL and paper_id in view["location"]):
            return dict(view, paper_id=paper_id, reference_url=url, archived=True)
    return view
