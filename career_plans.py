"""Single source of truth for Career Pro plans, credits and activation.

Plans (internal keys are kept stable so existing Dodo products and database
rows keep working; the display names are what users see):

    starter  -> "Starter"  one-time $3.99, 7 days, 1,000 credits, no auto-renew
    monthly  -> "Basic"    subscription $6.99 / month, 2,000 credits / month
    yearly   -> "Pro"      subscription $48 / year, 2,500 credits / month

Every place that activates Career Pro (webhook, checkout verification,
reconciliation) goes through the helpers below so the credit amounts and the
wallet reset rules can never drift apart again.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

from career_billing import _request

STARTER_DAYS = 7

PLANS: dict[str, dict[str, Any]] = {
    "starter": {
        "name": "Starter",
        "kind": "one_time",
        "env": "DODO_CAREER_STARTER_PRODUCT_ID",
        "price_usd": 3.99,
        "credits": 1000,
        "days": STARTER_DAYS,
        "billing_label": "$3.99 USD one-time · 7 days · no auto-renew",
    },
    "monthly": {
        "name": "Basic",
        "kind": "subscription",
        "env": "DODO_CAREER_MONTHLY_PRODUCT_ID",
        "price_usd": 6.99,
        "credits": 2000,
        "billing_label": "$6.99 USD billed monthly",
    },
    "yearly": {
        "name": "Pro",
        "kind": "subscription",
        "env": "DODO_CAREER_YEARLY_PRODUCT_ID",
        "price_usd": 48,
        "credits": 2500,
        "billing_label": "$48 USD billed annually",
        "effective_monthly_usd": 4,
        "savings_usd": 35.88,
        "savings_percent": 43,
    },
}
DEFAULT_PLAN = "starter"
SUBSCRIPTION_PLANS = {k for k, v in PLANS.items() if v["kind"] == "subscription"}

ENTITLEMENT_FIELDS = (
    "user_id,status,product_id,plan,source,dodo_checkout_id,dodo_payment_id,"
    "dodo_subscription_id,purchased_at,current_period_start,current_period_end,"
    "cancel_at_period_end,access_ends_at,monthly_credits,updated_at"
)


# ---------------------------------------------------------------- lookups
def product_id(plan: str) -> str:
    cfg = PLANS.get(plan)
    return (os.getenv(cfg["env"]) or "").strip() if cfg else ""


def products() -> dict[str, str]:
    return {plan: product_id(plan) for plan in PLANS}


def plan_for_product(pid: str) -> str | None:
    pid = str(pid or "").strip()
    if not pid:
        return None
    for plan, configured in products().items():
        if configured and configured == pid:
            return plan
    return None


def credits_for(plan: str | None, fallback: int = 2000) -> int:
    cfg = PLANS.get(str(plan or ""))
    return int(cfg["credits"]) if cfg else fallback


def payment_product_ids(payment: dict[str, Any] | None) -> list[str]:
    """Product ids on a Dodo payment (product_cart for one-time purchases)."""
    ids: list[str] = []
    if not isinstance(payment, dict):
        return ids
    cart = payment.get("product_cart") or []
    if isinstance(cart, list):
        for item in cart:
            if isinstance(item, dict) and item.get("product_id"):
                ids.append(str(item["product_id"]).strip())
    if payment.get("product_id"):
        ids.append(str(payment["product_id"]).strip())
    return [x for x in ids if x]


def is_starter_payment(payment: dict[str, Any] | None) -> bool:
    starter = product_id("starter")
    return bool(starter) and starter in payment_product_ids(payment)


def public_plans() -> dict[str, Any]:
    configured = products()
    out: dict[str, Any] = {"success": True, "default_plan": DEFAULT_PLAN}
    for plan, cfg in PLANS.items():
        out[plan] = {
            key: value for key, value in cfg.items() if key not in {"env"}
        } | {"configured": bool(configured[plan])}
    return out


# ---------------------------------------------------------------- time helpers
def _now() -> datetime:
    return datetime.now(timezone.utc)


def parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _next_month(value: datetime) -> datetime:
    from calendar import monthrange

    year = value.year + (1 if value.month == 12 else 0)
    month = 1 if value.month == 12 else value.month + 1
    day = min(value.day, monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


# ---------------------------------------------------------------- database
def read_entitlement(user_id: str) -> dict[str, Any] | None:
    r = _request(
        "GET",
        "/rest/v1/career_entitlements",
        params={"select": ENTITLEMENT_FIELDS, "user_id": f"eq.{user_id}", "limit": "1"},
    )
    if not r.ok:
        raise RuntimeError("Could not read Career Pro subscription status.")
    rows = r.json() or []
    return rows[0] if rows else None


def entitlement_is_live(row: dict[str, Any] | None) -> bool:
    if not row or row.get("status") != "active":
        return False
    ends = parse_dt(row.get("access_ends_at"))
    return not (ends and ends <= _now())


def has_running_subscription(row: dict[str, Any] | None) -> bool:
    """An active, auto-renewing Basic/Pro subscription (not set to cancel)."""
    return bool(
        entitlement_is_live(row)
        and row.get("plan") in SUBSCRIPTION_PLANS
        and row.get("dodo_subscription_id")
        and not row.get("cancel_at_period_end")
    )


def _upsert_entitlement(user_id: str, payload: dict[str, Any]) -> None:
    r = _request(
        "POST",
        "/rest/v1/career_entitlements",
        params={"on_conflict": "user_id"},
        json={"user_id": user_id, **payload},
        prefer="resolution=merge-duplicates,return=minimal",
    )
    if not r.ok:
        raise RuntimeError("Payment was verified, but EggyPDF could not save Career Pro access.")


def reset_wallet(
    user_id: str,
    allowance: int,
    *,
    cycle_end: datetime,
    action: str,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Give a fresh balance for a newly purchased plan (not additive)."""
    now = _now()
    r = _request(
        "POST",
        "/rest/v1/career_credit_wallets",
        params={"on_conflict": "user_id"},
        json={
            "user_id": user_id,
            "balance": int(allowance),
            "monthly_allowance": int(allowance),
            "cycle_start": now.isoformat(),
            "cycle_end": cycle_end.isoformat(),
        },
        prefer="resolution=merge-duplicates,return=minimal",
    )
    if not r.ok:
        raise RuntimeError("Career Pro is active, but credits could not be loaded yet.")
    try:
        _request(
            "POST",
            "/rest/v1/career_credit_events",
            json={
                "user_id": user_id,
                "event_type": "grant",
                "action": action,
                "amount": int(allowance),
                "balance_after": int(allowance),
                "metadata": metadata or {},
            },
            prefer="return=minimal",
        )
    except Exception:
        pass  # ledger is best-effort; the wallet balance is authoritative


# ---------------------------------------------------------------- activation
def activate_starter(
    user_id: str,
    *,
    payment: dict[str, Any],
    checkout_id: str | None = None,
) -> dict[str, Any]:
    """Grant (or re-grant) a 7-day Starter pass from a verified paid payment.

    Idempotent per payment id. Never downgrades a running Basic/Pro subscription
    and never re-activates a pass whose 7 days are already over.
    """
    pid = product_id("starter")
    payment_id = str(payment.get("payment_id") or payment.get("id") or "").strip() or None
    paid_at = parse_dt(payment.get("created_at")) or _now()
    paid_at = min(paid_at, _now())
    ends = paid_at + timedelta(days=STARTER_DAYS)
    result = {"plan": "starter", "access_ends_at": ends.isoformat()}

    if ends <= _now():
        return {**result, "active": False, "expired": True}

    existing = read_entitlement(user_id)
    if existing and payment_id and existing.get("dodo_payment_id") == payment_id and existing.get("plan") == "starter":
        return {**result, "active": entitlement_is_live(existing), "already_applied": True,
                "access_ends_at": existing.get("access_ends_at") or result["access_ends_at"]}
    if has_running_subscription(existing):
        return {"plan": existing.get("plan"), "active": True, "covered_by_subscription": True}

    _upsert_entitlement(
        user_id,
        {
            "status": "active",
            "product_id": pid,
            "plan": "starter",
            "source": "dodo",
            "dodo_subscription_id": None,
            "dodo_payment_id": payment_id,
            "dodo_checkout_id": checkout_id or str(payment.get("checkout_session_id") or "").strip() or None,
            "purchased_at": paid_at.isoformat(),
            "current_period_start": paid_at.isoformat(),
            "current_period_end": ends.isoformat(),
            "cancel_at_period_end": True,
            "access_ends_at": ends.isoformat(),
            "monthly_credits": credits_for("starter"),
        },
    )
    reset_wallet(
        user_id,
        credits_for("starter"),
        cycle_end=ends,
        action="starter_pass",
        metadata={"payment_id": payment_id},
    )
    return {**result, "active": True}


def _local_status(event_type: str, dodo_status: str) -> str:
    if event_type in {"subscription.active", "subscription.renewed"} or dodo_status == "active":
        return "active"
    if dodo_status == "on_hold" or event_type == "subscription.on_hold":
        return "on_hold"
    if dodo_status in {"cancelled", "failed", "expired"}:
        return dodo_status
    if event_type in {"subscription.cancelled", "subscription.failed", "subscription.expired"}:
        return event_type.split(".", 1)[1]
    raise RuntimeError(f"Unsupported subscription state: {dodo_status or event_type}")


def apply_subscription(
    user_id: str,
    *,
    plan: str,
    subscription: dict[str, Any],
    event_type: str = "",
    checkout_id: str | None = None,
    payment_id: str | None = None,
) -> dict[str, Any]:
    """Synchronize a Basic/Pro Dodo subscription into the account.

    * A non-active event from an OLD subscription never overwrites a newer
      active plan (e.g. a Starter pass or a replacement subscription).
    * A new subscription (or a plan change) starts a fresh credit wallet with
      that plan's allowance. Renewals of the same subscription keep the normal
      monthly refill handled by the wallet cycle.
    """
    if plan not in SUBSCRIPTION_PLANS:
        raise RuntimeError("Subscription product is not a Career Pro Basic/Pro plan.")
    sub_id = str(subscription.get("subscription_id") or subscription.get("id") or "").strip() or None
    dodo_status = str(subscription.get("status") or "").strip().lower()
    try:
        status = _local_status(event_type, dodo_status)
    except RuntimeError:
        # e.g. "pending" or informational events: nothing to change, and a 503
        # would only make Dodo retry the same event forever.
        return {"applied": False, "ignored": "unsupported_state", "plan": plan}
    cancel_next = bool(subscription.get("cancel_at_next_billing_date"))
    next_billing = subscription.get("next_billing_date")

    existing = read_entitlement(user_id)
    same_sub = bool(existing and sub_id and existing.get("dodo_subscription_id") == sub_id)

    if status != "active" and existing and not same_sub and entitlement_is_live(existing):
        return {"applied": False, "ignored": "stale_subscription_event", "plan": existing.get("plan")}

    new_cycle = status == "active" and (not same_sub or existing.get("plan") != plan or existing.get("status") != "active")

    payload: dict[str, Any] = {
        "status": status,
        "product_id": product_id(plan) or str(subscription.get("product_id") or ""),
        "plan": plan,
        "source": "dodo",
        "dodo_subscription_id": sub_id,
        "current_period_start": subscription.get("previous_billing_date"),
        "current_period_end": next_billing,
        "cancel_at_period_end": cancel_next,
        "access_ends_at": next_billing if cancel_next and status == "active" else None,
        "monthly_credits": credits_for(plan),
    }
    if new_cycle or not same_sub:
        payload["purchased_at"] = subscription.get("created_at") or _now().isoformat()
        # A previous Starter pass' payment/checkout ids must not linger on the row.
        payload["dodo_payment_id"] = payment_id
        payload["dodo_checkout_id"] = checkout_id
    else:
        if payment_id:
            payload["dodo_payment_id"] = payment_id
        if checkout_id:
            payload["dodo_checkout_id"] = checkout_id

    _upsert_entitlement(user_id, payload)

    if new_cycle:
        reset_wallet(
            user_id,
            credits_for(plan),
            cycle_end=_next_month(_now()),
            action=f"{plan}_subscription_start",
            metadata={"subscription_id": sub_id},
        )
    return {"applied": True, "status": status, "plan": plan, "new_cycle": new_cycle}


def mark_starter_refunded(payment_id: str) -> bool:
    """Revoke a Starter pass whose payment was refunded. Returns True if changed."""
    payment_id = str(payment_id or "").strip()
    if not payment_id:
        return False
    r = _request(
        "PATCH",
        "/rest/v1/career_entitlements",
        params={"dodo_payment_id": f"eq.{payment_id}", "plan": "eq.starter"},
        json={"status": "refunded", "access_ends_at": _now().isoformat()},
        prefer="return=representation",
    )
    if not r.ok:
        raise RuntimeError("Could not record the Starter refund.")
    return bool(r.json() or [])


def checkout_block_reason(user_id: str, plan: str) -> str | None:
    """Stop accidental double billing before a checkout is created."""
    row = read_entitlement(user_id)
    if has_running_subscription(row):
        current = PLANS.get(str(row.get("plan")), {}).get("name", "Career Pro")
        if plan == row.get("plan"):
            return f"Your {current} plan is already active."
        return (
            f"You already have an active {current} subscription. Cancel it from your "
            "account first; you keep access until the end of the paid period."
        )
    return None
