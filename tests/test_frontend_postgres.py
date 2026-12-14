"""Read contention and donation revisions through the real PostgreSQL-backed HTTP fixture."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import unittest

if __package__:
    from . import test_postgres_core as pg
else:
    import test_postgres_core as pg


@unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL test database")
class PublicReadTests(pg.PostgresFixture, pg.http.ThreeDatabaseHTTPFixture):
    def get(self, name):
        status, _, body = self._req("GET", "/api/frontend/" + name)
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_writer_does_not_block_directory_and_route_reads(self):
        store = self.rt.current_app.CONTROL_PLANE.store
        before = store.list_routes(desk="goldbach")
        self.assertTrue(before)
        with ThreadPoolExecutor(2) as workers:
            with store._tx():
                store._conn.execute("UPDATE desks SET visibility='reserve' WHERE slug='goldbach'")
                self.assertIn("goldbach", store.hidden_desk_slugs())
                self.assertEqual(store.list_routes(desk="goldbach"), [])
                # Other readers use committed visibility while the writer owns the lock.
                directory = workers.submit(self.get, "problems")
                routes = workers.submit(store.list_routes, desk="goldbach")
                self.assertIn("goldbach", [item["slug"] for item in directory.result(timeout=5)["items"]])
                self.assertEqual(routes.result(timeout=5), before)
            self.assertNotIn("goldbach", [item["slug"] for item in self.get("problems")["items"]])
            self.assertEqual(self._req("GET", "/api/frontend/desks/goldbach")[0], 404)

    def test_reconciliation_invalidates_the_read_model_across_connections(self):
        from web.three_db_guard import connect_service
        site = self.rt.current_app
        order = dict(out_trade_no="20261208090000123456", user_id="a" * 32, total_amount="5.00", status=2)
        lookup = "donations?tab=all&q=Example"
        self.assertFalse(self.get(lookup)["items"])
        with closing(connect_service(site.ZHIHU.db)) as db, db:
            site.donations.store_orders(db, [order], source="api", confirmed=True)
            site.donations.store_sponsors(db, [{"user": {"user_id": order["user_id"], "name": "Example"}}])
        self.assertEqual(self.get(lookup)["items"][0]["amount"], "¥5")
        with closing(connect_service(site.ZHIHU.db)) as db, db:
            site.donations.store_orders(db, [dict(order, remark="匿名")], source="api", confirmed=True)
        self.assertFalse(self.get(lookup)["items"])
