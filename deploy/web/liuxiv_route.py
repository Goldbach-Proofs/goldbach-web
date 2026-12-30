"""Only v1 is active. Keep historical citations off the desk's reading list."""

PAPER = {"id": "2612.0205v1", "url": "https://jihaoliu.org/abs/2612.0205v1/",
         "title": "Global Langlands functoriality over function fields"}
MOVING_URL = "https://jihaoliu.org/abs/2612.0205/"
V2_ID = "2612.0205v2"
V2_URL = "https://jihaoliu.org/abs/2612.0205v2/"


def reference(view):
    """Pin legacy links without rewriting the registered goal or citation."""
    if view["source"] == MOVING_URL and PAPER["id"] in view["location"]:
        return dict(view, paper_id=PAPER["id"], reference_url=PAPER["url"])
    if view["source"] == V2_URL:
        return dict(view, paper_id=V2_ID, reference_url=V2_URL, archived=True)
    return view
