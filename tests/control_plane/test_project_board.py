import unittest

from deploy.web.control_plane.errors import StoreError
from deploy.web.control_plane.project_board import LANES, PER_COLUMN, PER_LIST, page


class BoardPageTests(unittest.TestCase):
    def setUp(self):
        self.rows = [dict(id=f"T{i:06d}", module=f"Tower{i}", state="ready", waiting=[],
                          goal="x"*10000, report="y"*10000, plan={"statement": f"theorem target{i}"})
                     for i in range(1, 43)]

    def test_current_paper_first_without_losing_legacy_cards(self):
        for row in self.rows:
            row.update(archived=True, paper_id="2612.0205v1")
        self.rows[-1].update(archived=False, paper_id="2612.0205v2")
        for view in ("board", "columns", "lane", "list"):
            first = page(self.rows, view, stage="ready")["progress"]
            self.assertEqual(first[0]["paper_id"], "2612.0205v2")
            self.assertEqual(first[1]["id"], "T000001")
        self.assertEqual(page(self.rows, "list", query="v1")["board"]["total"], 41)

    def test_reward_pagination_and_top_pick(self):
        for i, row in enumerate(self.rows):
            row.update(blocking=42-i, created=i, reward=dict(points=i+1, seconds=i*180,
                       step=180, pool="development"))
        top = page(self.rows, "board", order="points")
        self.assertEqual(top["board"]["maxima"]["development"]["points"], 42)
        self.assertEqual(top["progress"][0]["id"], "T000042")
        self.assertEqual(page(self.rows, "list", order="blocking")["progress"][0]["id"], "T000001")
        for order in ("newest", "waiting", "points"):
            second = page(self.rows, "lane", stage="ready", order=order, number=2)
            self.assertEqual(second["progress"][0]["id"], self.rows[-1-PER_COLUMN]["id"])
        with self.assertRaises(StoreError):
            page(self.rows, "board", order="invalid")

    def test_developer_list_is_paged_without_reloading_reports(self):
        row = self.rows[0]
        people = [dict(handle=f"dev-{i}") for i in range(PER_LIST*2+1)]
        row.update(developers=people, claim_count=len(people))
        detail = page(self.rows, "task", task=row["id"])["task"]
        self.assertEqual(detail["developers"], people[:PER_LIST])
        self.assertEqual(detail["developer_pages"], 3)
        self.assertEqual(detail["claim_count"], len(people))
        last = page(self.rows, "developers", task=row["id"], number=3)
        self.assertEqual(last, dict(page=3, pages=3, total=len(people), developers=people[-1:]))
        self.assertEqual(page(self.rows, "list", query="dev-20")["board"]["total"], 1)
        with self.assertRaises(StoreError):
            page(self.rows, "developers", task=row["id"], number=0)

    def test_projection_and_detail(self):
        first = page(self.rows, "board")
        self.assertEqual(first["board"]["total"], 42)
        self.assertEqual(first["board"]["published"], 42)
        self.assertEqual(len(first["progress"]), PER_COLUMN)
        card = first["progress"][0]
        self.assertLessEqual(len(card["goal"]), 140)
        self.assertFalse({"report", "plan", "imports"} & set(card))
        self.assertEqual(page(self.rows, "task", task=card["id"])["task"], self.rows[0])
        with self.assertRaises(StoreError):
            page(self.rows, "task", task="T000999")

    def test_global_search_and_boundaries(self):
        self.assertEqual(page(self.rows, "lane", stage="ready", number=2)["progress"][0]["id"],
                         self.rows[PER_COLUMN]["id"])
        self.assertEqual(len(page(self.rows, "list")["progress"]), PER_LIST)
        self.assertEqual(page(self.rows, "columns", query="TARGET42")["progress"][0]["id"], "T000042")
        self.assertEqual(page(self.rows, "list", number=999)["board"]["page"], 5)
        for args in [dict(stage="other"), dict(query="x"*161), dict(number=-1)]:
            with self.assertRaises(StoreError):
                page(self.rows, "list", **args)

    def test_each_stage_is_independently_bounded(self):
        rows = []
        for state in ("proposal", "blocked", "ready", "failed", "review", "verified", "done"):
            for row in self.rows:
                rows.append(dict(row, kind=state, state="review" if state == "proposal" else state))
        initial = page(rows, "board")
        self.assertEqual(initial["board"]["counts"], dict.fromkeys(LANES, 42))
        self.assertEqual(len(initial["progress"]), PER_COLUMN * len(LANES))
        self.assertEqual(initial["board"]["published"], 252)
