"""Payment ownership and eligibility checks using the public reconciliation entry points."""
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from deploy import donations, participant_billing as billing


class ParticipantBillingTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        donations.setup(self.db)
        self.code = self.checkout('alice')
        self.payer = 'a' * 32
        self.deadline = int(time.time()) + 86400
        self.order = dict(out_trade_no='20260101120000001', user_id=self.payer, status=2,
                          plan_id=billing.PLAN_ID, total_amount='5.00', custom_order_id=self.code)

    def checkout(self, owner):
        url = urlsplit(billing.checkout_url(self.db, owner, '测试单位'))
        self.assertEqual(url.netloc, 'ifdian.net')
        args = parse_qs(url.query)
        self.assertEqual(args['plan_id'], ['e6132aa6fdd011f1891b525400c8052f'])
        self.assertEqual(args['product_type'], ['0'])
        self.assertEqual(args['remark'], ['测试单位'])
        self.assertNotEqual(args['remark'], args['custom_order_id'])
        return args['custom_order_id'][0]

    def confirm(self, **changes):
        donations.store_orders(self.db, [dict(self.order, **changes)], source='api', confirmed=True)

    def plan(self, deadline, payer=None):
        donations.store_sponsors(self.db, [dict(user={'user_id': payer or self.payer},
            sponsor_plans=[dict(plan_id=billing.PLAN_ID, expire_time=deadline)],
            current_plan=dict(plan_id='other', expire_time=self.deadline + 9000))])

    def test_api_confirmation_and_matching_plan_required(self):
        self.assertEqual(self.code, self.checkout('alice'))
        donations.store_orders(self.db, [self.order], source='webhook', confirmed=False)
        self.plan(self.deadline)
        self.assertEqual(billing.expires_at(self.db, 'alice'), 0)
        self.confirm(remark='测试单位')
        donations.store_sponsors(self.db, [dict(user={'user_id': self.payer}, sponsor_plans=[],
                                               current_plan=dict(plan_id='other', expire_time=self.deadline))])
        self.assertEqual(billing.expires_at(self.db, 'alice'), 0)
        self.plan(self.deadline)
        self.assertEqual(billing.expires_at(self.db, 'alice'), self.deadline)

    def test_ineligible_and_ambiguous_orders(self):
        for changes in [dict(status=1), dict(total_amount='0', show_amount='99'), dict(plan_id='other'),
                        dict(redeem_id='gift'), dict(product_type=1), dict(custom_order_id=''),
                        dict(remark=self.checkout('bob')), dict(custom_order_id='invalid', remark=self.code)]:
            with self.subTest(changes=changes):
                self.confirm(**changes)
                self.plan(self.deadline)
                self.assertEqual(self.db.execute('SELECT COUNT(*) FROM participant_subscriptions').fetchone()[0], 0)

    def test_exact_note_fallback_and_no_reassignment(self):
        bob = self.checkout('bob')
        self.assertNotEqual(self.code, bob)
        for _ in range(2):
            self.confirm(custom_order_id='', remark=self.code)
        self.confirm(user_id='b' * 32, custom_order_id=bob)
        self.confirm(out_trade_no='20260101120000002', custom_order_id=bob)
        self.confirm(out_trade_no='20260101120000003', user_id='b' * 32)
        self.plan(self.deadline, 'b' * 32)
        self.assertEqual(billing.expires_at(self.db, 'alice'), 0)
        self.plan(self.deadline)
        self.assertEqual(billing.expires_at(self.db, 'alice'), self.deadline)
        self.assertEqual(billing.expires_at(self.db, 'bob'), 0)

    def test_expiry_renewal_and_cancellation(self):
        self.confirm()
        self.plan(int(time.time()) - 1)
        self.assertEqual(billing.expires_at(self.db, 'alice'), 0)
        self.confirm(out_trade_no='20260201120000002', custom_order_id='')
        self.plan(self.deadline)
        self.plan(None)
        self.assertEqual(billing.expires_at(self.db, 'alice'), self.deadline)
        self.confirm(out_trade_no='20260301120000003', total_amount='0.00')
        self.plan(self.deadline + 6000)
        self.assertEqual(billing.expires_at(self.db, 'alice'), self.deadline)
        donations.store_sponsors(self.db, [dict(user={'user_id': self.payer}, sponsor_plans=[])])
        self.assertEqual(billing.expires_at(self.db, 'alice'), 0)

    def test_delayed_webhook_matched_by_api_in_same_pass(self):
        def api(endpoint, user, token, params):
            if endpoint == 'query-sponsor':
                return dict(list=[dict(user={'user_id': self.payer}, current_plan=dict(
                    plan_id=billing.PLAN_ID, expire_time=self.deadline))], total_page=1)
            return dict(list=[self.order] if 'out_trade_no' in params else [], total_page=1)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'contributor-links.sqlite3'
            with closing(sqlite3.connect(path)) as db:
                spoof = dict(self.order, custom_order_id=self.checkout('bob'))
                self.db.commit()
                self.db.backup(db)
                donations.store_orders(db, [spoof], source='webhook', confirmed=False)
                db.commit()
                donations.sync(path, 'creator', 'test', call=api)
                self.assertEqual(billing.expires_at(db, 'alice'), self.deadline)
                self.assertEqual(billing.expires_at(db, 'bob'), 0)
