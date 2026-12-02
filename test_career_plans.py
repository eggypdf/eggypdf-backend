"""Career Pro Starter / Basic / Pro activation rules against an in-memory Supabase."""
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from flask import Flask

import career_billing_routes as billing
import career_checkout_session_routes as checkout_routes
import career_plans
import career_reconcile_routes as reconcile
import career_webhook_routes as webhook

ENV = {
    "DODO_CAREER_STARTER_PRODUCT_ID": "prod_starter",
    "DODO_CAREER_MONTHLY_PRODUCT_ID": "prod_monthly",
    "DODO_CAREER_YEARLY_PRODUCT_ID": "prod_yearly",
}


class _Resp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self.ok = 200 <= status < 300
        self._body = body if body is not None else []

    def json(self):
        return self._body


class FakeSupabase:
    """Just enough PostgREST for career_plans (eq filters, upsert, patch)."""

    def __init__(self):
        self.tables = {"career_entitlements": [], "career_credit_wallets": [], "career_credit_events": [],
                       "career_billing_webhooks": []}

    @staticmethod
    def _match(row, params):
        for key, value in (params or {}).items():
            if key in {"select", "limit", "on_conflict", "order"}:
                continue
            if str(value).startswith("eq.") and str(row.get(key)) != str(value)[3:]:
                return False
        return True

    def __call__(self, method, path, **kwargs):
        table = path.rsplit("/", 1)[-1]
        rows = self.tables[table]
        params = kwargs.get("params") or {}
        body = kwargs.get("json")
        if method == "GET":
            return _Resp(200, [dict(r) for r in rows if self._match(r, params)])
        if method == "POST":
            conflict = params.get("on_conflict")
            if conflict:
                for r in rows:
                    if r.get(conflict) == body.get(conflict):
                        r.update(body)
                        return _Resp(201, [dict(r)])
            if table == "career_entitlements" and body.get("plan") not in (None, "starter", "monthly", "yearly", "creator", "admin"):
                return _Resp(400, {"code": "23514", "message": "plan check"})
            rows.append(dict(body))
            return _Resp(201, [dict(body)])
        if method == "PATCH":
            changed = []
            for r in rows:
                if self._match(r, params):
                    r.update(body)
                    changed.append(dict(r))
            return _Resp(200, changed)
        raise AssertionError(method)

    def ent(self, user="u1"):
        return next((r for r in self.tables["career_entitlements"] if r["user_id"] == user), None)

    def wallet(self, user="u1"):
        return next((r for r in self.tables["career_credit_wallets"] if r["user_id"] == user), None)


def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat()


NOW = datetime.now(timezone.utc)


def starter_payment(pid="pay_s1", created=None, user="u1"):
    return {
        "payment_id": pid,
        "status": "succeeded",
        "subscription_id": None,
        "checkout_session_id": "cks_s1",
        "created_at": _iso(created or NOW),
        "product_cart": [{"product_id": "prod_starter", "quantity": 1}],
        "metadata": {"account_user_id": user},
        "customer": {"email": "u@example.com"},
    }


def subscription(sub_id="sub_1", product="prod_monthly", status="active", **extra):
    return {"subscription_id": sub_id, "product_id": product, "status": status,
            "metadata": {"account_user_id": "u1"}, "next_billing_date": _iso(NOW + timedelta(days=30)),
            "previous_billing_date": _iso(NOW), **extra}


class CareerPlanRules(unittest.TestCase):
    def setUp(self):
        self.db = FakeSupabase()
        self.patches = [patch.dict(os.environ, ENV), patch.object(career_plans, "_request", self.db)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def test_starter_grants_1000_credits_for_7_days_without_renewal(self):
        result = career_plans.activate_starter("u1", payment=starter_payment())
        self.assertTrue(result["active"])
        ent = self.db.ent()
        self.assertEqual(ent["plan"], "starter")
        self.assertEqual(ent["monthly_credits"], 1000)
        self.assertTrue(ent["cancel_at_period_end"])
        self.assertIsNone(ent["dodo_subscription_id"])
        ends = career_plans.parse_dt(ent["access_ends_at"])
        self.assertAlmostEqual((ends - NOW).total_seconds(), 7 * 86400, delta=5)
        self.assertEqual(self.db.wallet()["balance"], 1000)
        self.assertEqual(self.db.wallet()["cycle_end"], ent["access_ends_at"])

    def test_starter_is_idempotent_per_payment(self):
        career_plans.activate_starter("u1", payment=starter_payment())
        self.db.wallet()["balance"] = 400  # user spent credits
        again = career_plans.activate_starter("u1", payment=starter_payment())
        self.assertTrue(again["already_applied"])
        self.assertEqual(self.db.wallet()["balance"], 400)

    def test_rebuying_starter_after_expiry_starts_fresh(self):
        career_plans.activate_starter("u1", payment=starter_payment("pay_old", NOW - timedelta(days=6, hours=23)))
        self.db.wallet()["balance"] = 0
        career_plans.activate_starter("u1", payment=starter_payment("pay_new"))
        self.assertEqual(self.db.wallet()["balance"], 1000)
        self.assertEqual(self.db.ent()["dodo_payment_id"], "pay_new")

    def test_old_starter_payment_never_reactivates(self):
        result = career_plans.activate_starter("u1", payment=starter_payment("pay_old", NOW - timedelta(days=8)))
        self.assertFalse(result["active"])
        self.assertTrue(result["expired"])
        self.assertIsNone(self.db.ent())

    def test_starter_never_downgrades_running_subscription(self):
        career_plans.apply_subscription("u1", plan="yearly", subscription=subscription(product="prod_yearly"))
        result = career_plans.activate_starter("u1", payment=starter_payment())
        self.assertTrue(result["covered_by_subscription"])
        self.assertEqual(self.db.ent()["plan"], "yearly")
        self.assertEqual(self.db.wallet()["balance"], 2500)

    def test_upgrade_from_starter_to_basic_resets_to_2000(self):
        career_plans.activate_starter("u1", payment=starter_payment())
        self.db.wallet()["balance"] = 350
        career_plans.apply_subscription("u1", plan="monthly", subscription=subscription(), event_type="subscription.active")
        ent = self.db.ent()
        self.assertEqual((ent["plan"], ent["monthly_credits"], ent["status"]), ("monthly", 2000, "active"))
        self.assertIsNone(ent["access_ends_at"])
        self.assertIsNone(ent["dodo_payment_id"])  # starter payment id cleared
        self.assertEqual(self.db.wallet()["balance"], 2000)

    def test_pro_gets_2500_and_renewal_does_not_refill_early(self):
        career_plans.apply_subscription("u1", plan="yearly", subscription=subscription(product="prod_yearly"), event_type="subscription.active")
        self.assertEqual(self.db.wallet()["balance"], 2500)
        self.db.wallet()["balance"] = 100
        career_plans.apply_subscription("u1", plan="yearly", subscription=subscription(product="prod_yearly"), event_type="subscription.renewed")
        self.assertEqual(self.db.wallet()["balance"], 100)

    def test_old_subscription_cancel_cannot_kill_new_starter(self):
        career_plans.apply_subscription("u1", plan="monthly", subscription=subscription("sub_old"))
        career_plans.apply_subscription("u1", plan="monthly", subscription=subscription("sub_old", status="cancelled"), event_type="subscription.cancelled")
        career_plans.activate_starter("u1", payment=starter_payment())
        res = career_plans.apply_subscription("u1", plan="monthly", subscription=subscription("sub_old", status="expired"), event_type="subscription.expired")
        self.assertEqual(res["ignored"], "stale_subscription_event")
        self.assertEqual(self.db.ent()["plan"], "starter")
        self.assertEqual(self.db.ent()["status"], "active")

    def test_same_subscription_cancel_is_applied(self):
        career_plans.apply_subscription("u1", plan="monthly", subscription=subscription("sub_1"))
        career_plans.apply_subscription("u1", plan="monthly", subscription=subscription("sub_1", status="cancelled"), event_type="subscription.cancelled")
        self.assertEqual(self.db.ent()["status"], "cancelled")

    def test_pending_state_is_ignored_not_retried(self):
        res = career_plans.apply_subscription("u1", plan="monthly", subscription=subscription(status="pending"), event_type="subscription.updated")
        self.assertFalse(res["applied"])

    def test_refund_revokes_starter(self):
        career_plans.activate_starter("u1", payment=starter_payment())
        self.assertTrue(career_plans.mark_starter_refunded("pay_s1"))
        self.assertEqual(self.db.ent()["status"], "refunded")
        self.assertFalse(career_plans.entitlement_is_live(self.db.ent()))

    def test_checkout_block_only_for_running_subscription(self):
        self.assertIsNone(career_plans.checkout_block_reason("u1", "starter"))
        career_plans.activate_starter("u1", payment=starter_payment())
        self.assertIsNone(career_plans.checkout_block_reason("u1", "monthly"))  # upgrade allowed
        self.assertIsNone(career_plans.checkout_block_reason("u1", "starter"))  # top-up allowed
        career_plans.apply_subscription("u1", plan="monthly", subscription=subscription())
        self.assertIn("already active", career_plans.checkout_block_reason("u1", "monthly"))
        self.assertIn("Cancel it", career_plans.checkout_block_reason("u1", "yearly"))
        self.db.ent()["cancel_at_period_end"] = True
        self.assertIsNone(career_plans.checkout_block_reason("u1", "yearly"))


class CareerPlanRoutes(unittest.TestCase):
    def setUp(self):
        self.db = FakeSupabase()
        self.patches = [
            patch.dict(os.environ, {**ENV, "DODO_PAYMENTS_WEBHOOK_KEY": "whsec_dGVzdHNlY3JldHRlc3RzZWNyZXQ=",
                                    "DODO_PAYMENTS_API_KEY": "k"}),
            patch.object(career_plans, "_request", self.db),
            patch.object(webhook, "_request", self.db),
        ]
        for p in self.patches:
            p.start()
        app = Flask(__name__)
        for bp in (billing.billing_bp, checkout_routes.checkout_session_bp, reconcile.reconcile_bp, webhook.webhook_bp):
            app.register_blueprint(bp)
        self.client = app.test_client()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def _signed(self, payload, msg_id):
        from standardwebhooks.webhooks import Webhook
        raw = json.dumps(payload)
        ts = datetime.now(timezone.utc)
        sig = Webhook(os.environ["DODO_PAYMENTS_WEBHOOK_KEY"]).sign(msg_id, ts, raw)
        return raw, {"webhook-id": msg_id, "webhook-timestamp": str(int(ts.timestamp())), "webhook-signature": sig}

    def test_webhook_payment_succeeded_activates_starter_once(self):
        raw, headers = self._signed({"type": "payment.succeeded", "data": starter_payment()}, "msg_1")
        r = self.client.post("/api/webhooks/dodo", data=raw, headers=headers, content_type="application/json")
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(self.db.ent()["plan"], "starter")
        r2 = self.client.post("/api/webhooks/dodo", data=raw, headers=headers, content_type="application/json")
        self.assertTrue(r2.get_json()["duplicate"])

    def test_webhook_subscription_payment_does_not_create_starter(self):
        pay = starter_payment()
        pay["subscription_id"] = "sub_1"
        pay["product_cart"] = None
        raw, headers = self._signed({"type": "payment.succeeded", "data": pay}, "msg_2")
        r = self.client.post("/api/webhooks/dodo", data=raw, headers=headers, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(self.db.ent())

    def test_webhook_pro_subscription_sets_2500(self):
        raw, headers = self._signed({"type": "subscription.active", "data": subscription(product="prod_yearly")}, "msg_3")
        r = self.client.post("/api/webhooks/dodo", data=raw, headers=headers, content_type="application/json")
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(self.db.ent()["monthly_credits"], 2500)
        self.assertEqual(self.db.wallet()["balance"], 2500)

    @patch.object(billing, "wallet", return_value={"balance": 1000, "monthly_allowance": 1000})
    @patch.object(billing, "_payment_record")
    @patch.object(billing, "_checkout_record")
    @patch.object(billing, "_user", return_value={"id": "u1", "email": "u@example.com"})
    def test_return_page_verification_activates_starter(self, _user, checkout, payment, _wallet):
        checkout.return_value = {"payment_status": "succeeded", "payment_id": "pay_s1"}
        payment.return_value = starter_payment()
        r = self.client.get("/api/billing/checkout/cks_s1")
        data = r.get_json()
        self.assertEqual(r.status_code, 200, data)
        self.assertTrue(data["active"])
        self.assertEqual(data["plan"], "starter")
        self.assertEqual(self.db.ent()["dodo_checkout_id"], "cks_s1")

    @patch.object(billing, "_payment_record")
    @patch.object(billing, "_checkout_record")
    @patch.object(billing, "_user", return_value={"id": "u2", "email": "x@example.com"})
    def test_return_page_rejects_other_accounts_starter(self, _user, checkout, payment):
        checkout.return_value = {"payment_status": "succeeded", "payment_id": "pay_s1"}
        payment.return_value = starter_payment()
        r = self.client.get("/api/billing/checkout/cks_s1")
        self.assertEqual(r.status_code, 403)
        self.assertIsNone(self.db.ent("u2"))

    @patch.object(reconcile, "wallet", return_value={"balance": 1000})
    @patch.object(reconcile.career_routes, "_dodo")
    @patch.object(reconcile, "current_account_user", return_value={"id": "u1", "email": "u@example.com"})
    def test_reconcile_checkout_activates_starter(self, _user, dodo, _wallet):
        def fake(method, path, **kw):
            if path.startswith("/checkouts/"):
                return {"payment_id": "pay_s1", "payment_status": "succeeded"}
            return starter_payment()
        dodo.side_effect = fake
        r = self.client.get("/api/billing/reconcile/cks_s1")
        data = r.get_json()
        self.assertEqual(r.status_code, 200, data)
        self.assertTrue(data["active"])
        self.assertEqual(data["plan"], "starter")

    @patch.object(checkout_routes.requests, "post")
    @patch.object(checkout_routes, "current_account_user", return_value={"id": "u1", "email": "u@example.com"})
    def test_checkout_session_accepts_starter_and_blocks_double_subscription(self, _user, post):
        post.return_value = type("R", (), {"status_code": 200, "ok": True,
                                           "json": lambda self: {"checkout_url": "https://pay", "session_id": "cks_x"}})()
        r = self.client.post("/api/billing/checkout-session", json={"plan": "starter"})
        self.assertEqual(r.status_code, 200, r.get_json())
        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["product_cart"][0]["product_id"], "prod_starter")
        self.assertEqual(sent["metadata"]["plan"], "starter")

        career_plans.apply_subscription("u1", plan="monthly", subscription=subscription())
        r = self.client.post("/api/billing/checkout-session", json={"plan": "yearly"})
        self.assertEqual(r.status_code, 409)
        r = self.client.post("/api/billing/checkout-session", json={"plan": "gold"})
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main()
