"""Career Pro V1 billing API.

Starter/Basic/Pro checkout selection, account credit status and creator-code
redemption live here so the existing PDF and ATS routes stay independent.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request

import career_plans
import career_routes
from account_routes import current_account_user, get_career_entitlement, grant_career_pro
from career_billing import _request, recent_events, redeem_creator_code, wallet

billing_bp = Blueprint("billing", __name__, url_prefix="/api/billing")
MONTHLY_CREDITS = career_plans.credits_for("monthly")  # legacy name, Basic plan
SUCCESS_STATES = {"succeeded", "success", "paid"}


def _products() -> dict[str, str]:
    return career_plans.products()


def _user():
    return current_account_user(required=True)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _plan_for_product(product_id: str) -> str | None:
    return career_plans.plan_for_product(product_id)


def _entitlement_full(user_id: str) -> dict | None:
    r = _request(
        "GET",
        "/rest/v1/career_entitlements",
        params={
            "select": "user_id,status,product_id,plan,source,dodo_checkout_id,dodo_payment_id,dodo_subscription_id,purchased_at,current_period_start,current_period_end,cancel_at_period_end,access_ends_at,monthly_credits,updated_at",
            "user_id": f"eq.{user_id}",
            "limit": "1",
        },
    )
    if not r.ok:
        raise RuntimeError("Could not read Career Pro subscription status.")
    rows = r.json() or []
    return rows[0] if rows else None


def _save_subscription_fields(
    user_id: str,
    *,
    plan: str,
    product_id: str,
    checkout_id: str | None,
    payment_id: str | None,
    subscription: dict,
) -> None:
    career_plans.apply_subscription(
        user_id,
        plan=plan,
        subscription=subscription,
        checkout_id=checkout_id,
        payment_id=payment_id,
    )
    try:
        wallet(user_id, refresh=True)
    except RuntimeError:
        # Entitlement is authoritative. A temporary wallet/RPC issue must
        # never make a paid account look free.
        pass


def _checkout_record(identifier: str) -> dict:
    if not career_routes._valid(identifier, "cks_"):
        raise ValueError("Invalid checkout identifier.")
    return career_routes._dodo("GET", f"/checkouts/{identifier}")


def _payment_record(payment_id: str) -> dict:
    if not career_routes._valid(payment_id, "pay_"):
        raise ValueError("Invalid payment identifier returned by Dodo Payments.")
    return career_routes._dodo("GET", f"/payments/{payment_id}")


def _subscription_record(subscription_id: str) -> dict:
    if not career_routes._valid(subscription_id, "sub_"):
        raise ValueError("Invalid subscription identifier returned by Dodo Payments.")
    return career_routes._dodo("GET", f"/subscriptions/{subscription_id}")


@billing_bp.get("/plans")
def plans():
    return jsonify(career_plans.public_plans())


@billing_bp.get("/me")
def me():
    try:
        user = _user()
        entitlement = _entitlement_full(user["id"])
        active = bool(entitlement and entitlement.get("status") == "active")

        # Career Pro entitlement is authoritative. Credits are supplementary and
        # must not make /me fail or make a paid account render as Free.
        credit_wallet = None
        credit_error = None
        if active:
            try:
                credit_wallet = wallet(user["id"], refresh=True)
            except RuntimeError as exc:
                credit_error = str(exc)

        return jsonify(
            {
                "success": True,
                "user": {"id": user.get("id"), "email": user.get("email")},
                "career_pro": {"active": active, "entitlement": entitlement},
                "credits": credit_wallet,
                "credits_available": credit_wallet is not None,
                "credits_error": credit_error,
            }
        )
    except PermissionError as exc:
        return jsonify({"success": False, "error": str(exc)}), 401
    except RuntimeError as exc:
        return jsonify({"success": False, "error": str(exc)}), 503


@billing_bp.get("/credits/history")
def credit_history():
    try:
        user = _user()
        return jsonify({"success": True, "events": recent_events(user["id"], 30)})
    except PermissionError as exc:
        return jsonify({"success": False, "error": str(exc)}), 401
    except RuntimeError as exc:
        return jsonify({"success": False, "error": str(exc)}), 503


@billing_bp.post("/creator-code/redeem")
def redeem_code():
    try:
        user = _user()
        data = request.get_json(silent=True) or {}
        result = redeem_creator_code(user["id"], data.get("code") or "")
        status = 200 if result.get("success") else 400
        if result.get("success"):
            try:
                result["wallet"] = wallet(user["id"], refresh=True)
            except RuntimeError:
                result["wallet"] = None
        else:
            # The RPC returns a human-readable `message` for expected failures
            # such as invalid, expired, inactive, or already-claimed codes.
            # Mirror it into `error` so every frontend can display the exact
            # reason instead of a generic redemption failure.
            result["error"] = result.get("message") or "Could not redeem this Creator Code."
        return jsonify(result), status
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except PermissionError as exc:
        return jsonify({"success": False, "error": str(exc)}), 401
    except RuntimeError as exc:
        return jsonify({"success": False, "error": str(exc)}), 503


@billing_bp.post("/checkout")
def checkout():
    try:
        user = _user()
        data = request.get_json(silent=True) or {}
        plan = (data.get("plan") or career_plans.DEFAULT_PLAN).strip().lower()
        if plan == "annual":
            plan = "yearly"
        products = _products()
        if plan not in products:
            return jsonify({"success": False, "error": "Choose Starter, Basic or Pro."}), 400
        product_id = products[plan]
        if not product_id:
            return jsonify({"success": False, "error": f"Career Pro {career_plans.PLANS[plan]['name']} checkout is not configured yet."}), 503
        blocked = career_plans.checkout_block_reason(user["id"], plan)
        if blocked:
            return jsonify({"success": False, "error": blocked, "already_active": True}), 409

        record = career_routes._dodo(
            "POST",
            "/checkouts",
            json={
                "product_cart": [{"product_id": product_id, "quantity": 1}],
                "customer": {"email": user.get("email")},
                "return_url": os.getenv(
                    "CAREER_PRO_RETURN_URL",
                    "https://eggypdf.com/ats-checker.html?career_pro=return",
                ),
                "metadata": {
                    "product": "career_pro",
                    "plan": plan,
                    "account_user_id": user["id"],
                    "source": "eggypdf",
                },
            },
        )
        url = record.get("checkout_url")
        session_id = record.get("session_id")
        if not url or not session_id:
            raise RuntimeError("Payment service returned an incomplete checkout session.")
        return jsonify({"success": True, "plan": plan, "checkout_url": url, "session_id": session_id})
    except PermissionError as exc:
        return jsonify({"success": False, "error": str(exc)}), 401
    except RuntimeError as exc:
        return jsonify({"success": False, "error": str(exc)}), 503


@billing_bp.get("/checkout/<identifier>")
def verify_checkout(identifier: str):
    """Server-side verification of a recurring Career Pro checkout."""
    try:
        user = _user()
        checkout = _checkout_record(identifier)
        checkout_status = (checkout.get("payment_status") or checkout.get("status") or "").strip().lower()
        payment_id = (checkout.get("payment_id") or "").strip()
        if checkout_status not in SUCCESS_STATES or not payment_id:
            return jsonify({"success": True, "paid": False, "active": False, "payment_status": checkout_status or None})

        payment = _payment_record(payment_id)
        payment_status = (payment.get("status") or "").strip().lower()
        if payment_status not in SUCCESS_STATES:
            return jsonify({"success": True, "paid": False, "active": False, "payment_status": payment_status or None})
        if (payment.get("checkout_session_id") or "").strip() != identifier:
            raise PermissionError("Payment verification did not match this checkout session.")

        subscription_id = (payment.get("subscription_id") or "").strip()
        if not subscription_id:
            if not career_plans.is_starter_payment(payment):
                raise ValueError("This payment is not an EggyPDF Career Pro plan.")
            owner = str((payment.get("metadata") or {}).get("account_user_id") or "").strip()
            if owner != user["id"]:
                raise PermissionError("This Career Pro payment belongs to a different EggyPDF account.")
            result = career_plans.activate_starter(user["id"], payment=payment, checkout_id=identifier)
            credits = None
            if result.get("active"):
                try:
                    credits = wallet(user["id"], refresh=True)
                except RuntimeError:
                    credits = None
            return jsonify({
                "success": True,
                "paid": True,
                "active": bool(result.get("active")),
                "expired": bool(result.get("expired")),
                "payment_status": payment_status or "succeeded",
                "plan": result.get("plan") or "starter",
                "access_ends_at": result.get("access_ends_at"),
                "credits": credits,
            })
        subscription = _subscription_record(subscription_id)
        product_id = (subscription.get("product_id") or "").strip()
        plan = _plan_for_product(product_id)
        if not plan:
            raise PermissionError("The verified subscription is not an EggyPDF Career Pro plan.")

        payment_meta = payment.get("metadata") or {}
        subscription_meta = subscription.get("metadata") or {}
        owner = str(
            payment_meta.get("account_user_id")
            or subscription_meta.get("account_user_id")
            or ""
        ).strip()
        if owner != user["id"]:
            raise PermissionError("This Career Pro subscription belongs to a different EggyPDF account.")

        sub_status = (subscription.get("status") or "").strip().lower()
        if sub_status not in {"active", "on_hold"}:
            return jsonify({"success": True, "paid": True, "active": False, "subscription_status": sub_status, "plan": plan})

        _save_subscription_fields(
            user["id"],
            plan=plan,
            product_id=product_id,
            checkout_id=identifier,
            payment_id=payment_id,
            subscription=subscription,
        )
        entitlement = _entitlement_full(user["id"])
        active = bool(entitlement and entitlement.get("status") == "active")
        credits = None
        if active:
            try:
                credits = wallet(user["id"], refresh=True)
            except RuntimeError:
                credits = None
        return jsonify(
            {
                "success": True,
                "paid": True,
                "active": active,
                "payment_status": payment_status or "succeeded",
                "subscription_status": sub_status,
                "plan": plan,
                "subscription_id": subscription_id,
                "credits": credits,
            }
        )
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except PermissionError as exc:
        return jsonify({"success": False, "error": str(exc)}), 403
    except RuntimeError as exc:
        message = str(exc)
        if "could not find the requested checkout resource" in message.lower():
            return jsonify({"success": False, "error": "This checkout session is no longer available.", "stale_checkout": True}), 404
        return jsonify({"success": False, "error": message}), 503
