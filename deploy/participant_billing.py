"""Bind an API-confirmed Afdian payment to one Zhihu subject and verify plan expiry."""
import re
import secrets
import time
from urllib.parse import urlencode

PLAN_ID = 'e6132aa6fdd011f1891b525400c8052f'
_CODE = re.compile(r'GB[0-9a-f]{30}')


def setup(db):
    # May run inside the sponsor migration. Do not commit its transaction.
    db.execute('''CREATE TABLE IF NOT EXISTS participant_checkouts(
        owner TEXT PRIMARY KEY, code TEXT UNIQUE NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS participant_subscriptions(
        owner TEXT PRIMARY KEY, afdian_user_id TEXT UNIQUE NOT NULL,
        expires_at INTEGER NOT NULL DEFAULT 0)''')
    db.execute('''CREATE TABLE IF NOT EXISTS participant_payments(
        out_trade_no TEXT PRIMARY KEY, afdian_user_id TEXT NOT NULL,
        created_at INTEGER NOT NULL, paid INTEGER NOT NULL)''')
    db.execute('''CREATE INDEX IF NOT EXISTS participant_payment_latest
        ON participant_payments(afdian_user_id, created_at, out_trade_no)''')


def checkout_url(db, uid, name):
    """Keep a stable reference across refreshes and concurrent tabs."""
    if not uid:
        raise ValueError('sign-in required')
    db.execute('''INSERT INTO participant_checkouts(owner,code) VALUES(?,?)
                  ON CONFLICT(owner) DO NOTHING''', (uid, 'GB' + secrets.token_hex(15)))
    code = db.execute('SELECT code FROM participant_checkouts WHERE owner=?', (uid,)).fetchone()[0]
    return 'https://ifdian.net/order/create?' + urlencode({
        'plan_id': PLAN_ID, 'product_type': 0, 'month': 1, 'custom_order_id': code, 'remark': name,
    })


def expires_at(db, uid):
    row = db.execute('SELECT expires_at FROM participant_subscriptions WHERE owner=? AND expires_at>?',
                     (uid, int(time.time()))).fetchone()
    return row[0] if row else 0


def confirmed_order(db, order, item):
    """Only called with query-order data. Webhook notes and custom IDs are untrusted."""
    if order['plan_id'] != PLAN_ID:
        return
    payer = order['user_id']
    paid = (order['status'] == 2 and order['total_cents'] > 0 and not item.get('redeem_id')
            and item.get('product_type', 0) == 0)
    # Keep non-cash orders too so a redemption cannot extend an old payment.
    db.execute('''INSERT INTO participant_payments(out_trade_no,afdian_user_id,created_at,paid)
                  VALUES(?,?,?,?) ON CONFLICT(out_trade_no) DO UPDATE SET paid=excluded.paid
                  WHERE participant_payments.afdian_user_id=excluded.afdian_user_id''',
               (order['out_trade_no'], payer, order['created_at'], int(paid)))
    if not paid:
        if order['status'] != 2:
            db.execute('''UPDATE participant_subscriptions SET expires_at=0 WHERE afdian_user_id=?
                          AND ?=(SELECT out_trade_no FROM participant_payments WHERE afdian_user_id=?
                                 ORDER BY created_at DESC,out_trade_no DESC LIMIT 1)''',
                       (payer, order['out_trade_no'], payer))
        return
    code = order['custom_order_id'] or order['remark']
    if not _CODE.fullmatch(code) or (_CODE.fullmatch(order['remark']) and order['remark'] != code):
        return
    # Never overwrite an existing association in either direction, even after expiry.
    db.execute('''INSERT INTO participant_subscriptions(owner,afdian_user_id)
                  SELECT c.owner,p.afdian_user_id FROM participant_checkouts c, participant_payments p
                  WHERE c.code=? AND p.out_trade_no=? AND p.afdian_user_id=? AND p.paid=1
                  ON CONFLICT DO NOTHING''', (code, order['out_trade_no'], payer))


def sync_plan(db, payer, item):
    """Use the plan's Unix deadline rather than guessing a month from an order date."""
    plans = item.get('sponsor_plans')
    current = item.get('current_plan')
    if not isinstance(plans, list) and not isinstance(current, dict):
        return
    candidates = [*(plans if isinstance(plans, list) else []), current]
    deadlines = [p.get('expire_time') for p in candidates
                 if isinstance(p, dict) and p.get('plan_id') == PLAN_ID]
    valid = [t for t in deadlines if type(t) is int and 0 <= t < 4_102_444_800]
    if not valid and (deadlines or not isinstance(plans, list)):
        return
    expiry = max(valid, default=0)
    db.execute('''UPDATE participant_subscriptions SET expires_at=? WHERE afdian_user_id=?
                  AND (expires_at>? OR 1=(SELECT paid FROM participant_payments WHERE afdian_user_id=?
                       ORDER BY created_at DESC,out_trade_no DESC LIMIT 1))''',
               (expiry, payer, expiry, payer))
