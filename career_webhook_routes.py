"""Dodo Payments webhook synchronization for Career Pro (Starter, Basic, Pro).

Dodo follows the Standard Webhooks specification. We verify the exact raw body
before changing any EggyPDF entitlement state and use webhook-id for idempotency.
"""
from __future__ import annotations

import json
import os
from typing import Any

from flask import Blueprint, jsonify, request
from standardwebhooks.webhooks import Webhook

import career_plans
from career_billing import _request

webhook_bp = Blueprint("career_webhooks", __name__, url_prefix="/api/webhooks")
_plan_for_product = career_plans.plan_for_product  # backwards-compatible name


def _safe_supabase_error(resp, fallback: str) -> str:
    """Return non-secret PostgREST diagnostics for webhook troubleshooting."""
    detail = ""
    try:
        body = resp.json()
        if isinstance(body, dict):
            code = str(body.get("code") or "").strip()
            message = str(body.get("message") or body.get("error") or "").strip()
            hint = str(body.get("hint") or "").strip()
            parts = [x for x in [code, message, hint] if x]
            detail = " | ".join(parts)
    except Exception:
        detail = ""
    suffix = f" Supabase HTTP {resp.status_code}."
    if detail:
        suffix += f" {detail}"
    return fallback + suffix


def _already_processed(webhook_id: str) -> bool:
    r = _request(
        "GET",
        "/rest/v1/career_billing_webhooks",
        params={"select": "webhook_id", "webhook_id": f"eq.{webhook_id}", "limit": "1"},
    )
    if not r.ok:
        raise RuntimeError(_safe_supabase_error(r, "Could not check webhook idempotency."))
    return bool(r.json() or [])


def _mark_processed(webhook_id: str, event_type: str) -> None:
    r = _request(
        "POST",
        "/rest/v1/career_billing_webhooks",
        json={"webhook_id": webhook_id, "event_type": event_type},
        prefer="return=minimal",
    )
    if not r.ok and r.status_code != 409:
        raise RuntimeError(_safe_supabase_error(r, "Could not record webhook processing."))


def _sync_subscription(event_type: str, sub: dict[str, Any]) -> None:
    plan = career_plans.plan_for_product(str(sub.get("product_id") or ""))
    if plan == "starter":
        return  # Starter is one-time; it is handled by payment.succeeded.
    if not plan:
        raise RuntimeError("Dodo subscription product does not match the configured Career Pro product IDs.")

    metadata = sub.get("metadata") or {}
    user_id = str(metadata.get("account_user_id") or "").strip()
    if not user_id:
        raise RuntimeError("Dodo subscription metadata is missing account_user_id.")

    career_plans.apply_subscription(user_id, plan=plan, subscription=sub, event_type=event_type)


def _sync_payment(event_type: str, payment: dict[str, Any]) -> str:
    """Handle one-time Starter payments and Starter refunds."""
    if event_type == "payment.succeeded":
        if payment.get("subscription_id") or not career_plans.is_starter_payment(payment):
            return "ignored"
        metadata = payment.get("metadata") or {}
        user_id = str(metadata.get("account_user_id") or "").strip()
        if not user_id:
            # Not linkable from the webhook alone; checkout verification on the
            # return page (email-matched) will activate it instead.
            return "unlinked"
        career_plans.activate_starter(user_id, payment=payment)
        return "starter_activated"
    return "ignored"


def _sync_refund(refund: dict[str, Any]) -> str:
    if career_plans.mark_starter_refunded(str(refund.get("payment_id") or "")):
        return "starter_refunded"
    return "ignored"


@webhook_bp.post("/dodo")
def dodo_webhook():
    secret = os.getenv("DODO_PAYMENTS_WEBHOOK_KEY", "").strip()
    if not secret:
        return jsonify({"error": "Webhook verification is not configured."}), 503

    raw = request.get_data(as_text=True)
    wh_headers = {
        "webhook-id": request.headers.get("webhook-id", ""),
        "webhook-signature": request.headers.get("webhook-signature", ""),
        "webhook-timestamp": request.headers.get("webhook-timestamp", ""),
    }
    try:
        Webhook(secret).verify(raw, wh_headers)
    except Exception:
        return jsonify({"error": "Invalid webhook signature."}), 401

    webhook_id = wh_headers["webhook-id"].strip()
    if not webhook_id:
        return jsonify({"error": "Missing webhook id."}), 400

    try:
        if _already_processed(webhook_id):
            return jsonify({"received": True, "duplicate": True})

        payload = json.loads(raw)
        event_type = str(payload.get("type") or "").strip()
        data = payload.get("data") or {}
        if event_type.startswith("subscription."):
            _sync_subscription(event_type, data)
        elif event_type == "payment.succeeded":
            _sync_payment(event_type, data)
        elif event_type == "refund.succeeded":
            _sync_refund(data)

        _mark_processed(webhook_id, event_type or "unknown")
        return jsonify({"received": True})
    except (ValueError, TypeError, json.JSONDecodeError):
        return jsonify({"error": "Invalid webhook payload."}), 400
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503
