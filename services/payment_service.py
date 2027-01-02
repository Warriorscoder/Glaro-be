"""Paddle Billing checkout for orders.

The server creates the Paddle transaction from the order's frozen price and
saves its id on the order. Payments and refunds are matched on that id only, so
nothing the browser sends can attach a payment to an order. Payment is recorded
by both `confirm` and the webhook; `record_order_payment` is safe to repeat.
"""

import hashlib
import hmac
import json
import logging
import time
from typing import Optional

import requests
from fastapi import HTTPException
from supabase import Client

from config import Settings
from services.order_service import db_call, own_order

logger = logging.getLogger(__name__)

PADDLE_API_BASE = {
    "sandbox": "https://sandbox-api.paddle.com",
    "production": "https://api.paddle.com",
}

# Paid is final for money; completed is Paddle's post-processing. Accept both so
# a checkout that is still settling doesn't bounce a buyer who has been charged.
SETTLED_STATUSES = {"paid", "completed"}

# Reject webhooks signed longer ago than this — limits replay of a captured request.
WEBHOOK_TOLERANCE_SECONDS = 300


# ──────────────────────────────────────────────
# Paddle API
# ──────────────────────────────────────────────

def _require_paddle(settings: Settings) -> None:
    if not settings.paddle_api_key or not settings.paddle_client_token:
        raise HTTPException(status_code=503, detail="Paddle is not configured.")
    if settings.paddle_environment not in PADDLE_API_BASE:
        raise HTTPException(status_code=503, detail="PADDLE_ENVIRONMENT must be sandbox or production.")


def _paddle_request(method: str, path: str, settings: Settings, payload: Optional[dict] = None) -> dict:
    """Call the Paddle API and return its `data` object."""
    url = f"{PADDLE_API_BASE[settings.paddle_environment]}{path}"
    try:
        res = requests.request(
            method,
            url,
            json=payload,
            headers={
                "Authorization": f"Bearer {settings.paddle_api_key}",
                "Content-Type": "application/json",
            },
            timeout=15,
        )
    except requests.RequestException as e:
        logger.error(f"Paddle {method} {path} failed to connect: {e}")
        raise HTTPException(status_code=502, detail="Could not reach Paddle.")

    if res.status_code >= 400:
        # Paddle's error body names the failing field; log it, don't leak it.
        logger.error(f"Paddle {method} {path} returned {res.status_code}: {res.text}")
        if res.status_code == 404:
            raise HTTPException(status_code=404, detail="Paddle transaction not found.")
        raise HTTPException(status_code=502, detail="Paddle rejected the request.")

    return res.json().get("data") or {}


# ──────────────────────────────────────────────
# Recording a payment
# ──────────────────────────────────────────────

def _amount_usd(transaction: dict) -> Optional[float]:
    """Charged before tax, in dollars. None if charged in another currency, and
    then the order's own USD price is recorded instead."""
    totals = (transaction.get("details") or {}).get("totals") or {}
    if (totals.get("currency_code") or transaction.get("currency_code")) != "USD":
        return None
    try:
        return round((int(totals["subtotal"]) - int(totals.get("discount") or 0)) / 100, 2)
    except (KeyError, TypeError, ValueError):
        return None


def _checkout_email(transaction: dict, settings: Settings) -> Optional[str]:
    """The email typed at Paddle. Useful for support, never worth failing for."""
    if not transaction.get("customer_id"):
        return None
    try:
        return _paddle_request("GET", f"/customers/{transaction['customer_id']}", settings).get("email")
    except HTTPException:
        return None


def _record_payment(supabase: Client, transaction: dict, settings: Settings) -> Optional[dict]:
    return supabase.rpc("record_order_payment", {
        "p_transaction": transaction["id"],
        "p_amount": _amount_usd(transaction),
        "p_email": _checkout_email(transaction, settings),
    }).execute().data


# ──────────────────────────────────────────────
# Checkout
# ──────────────────────────────────────────────

def _new_transaction(order: dict, user: dict, settings: Settings) -> dict:
    return _paddle_request("POST", "/transactions", settings, {
        "items": [{
            "quantity": 1,
            # Non-catalog price: orders are priced individually, so the price
            # lives on the transaction, attached to one product.
            "price": {
                "product_id": settings.paddle_product_id,
                "name": "Glaro store list",
                "description": f"{order['store_count']} Shopify stores",
                "unit_price": {"amount": str(order["price_usd"] * 100), "currency_code": "USD"},
                # Paddle adds tax on top, as the site says.
                "tax_mode": "external",
                # min == max hides Paddle's quantity stepper: an order is bought once.
                "quantity": {"minimum": 1, "maximum": 1},
            },
        }],
        "custom_data": {"order_id": order["id"], "user_id": user["id"]},
    })


def open_checkout(supabase: Client, order_id: str, user: dict, settings: Settings) -> dict:
    _require_paddle(settings)
    if not settings.paddle_product_id:
        raise HTTPException(status_code=503, detail="Paddle product is not configured.")

    order = own_order(supabase, order_id, user, ",paddle_transaction_id")
    if order["status"] == "paid":
        raise HTTPException(status_code=409, detail="This order is already paid. You can find it in your library.")
    if order["status"] != "pending":
        raise HTTPException(status_code=410, detail="This order has expired. Please start a new one.")

    # Reuse the open transaction, so two tabs cannot charge the customer twice.
    current = order.get("paddle_transaction_id")
    if current:
        existing = _paddle_request("GET", f"/transactions/{current}", settings)
        if existing.get("status") in SETTLED_STATUSES:
            db_call("Payment record", lambda: _record_payment(supabase, existing, settings))
            raise HTTPException(status_code=409, detail="This order is already paid. You can find it in your library.")

    if not current or existing.get("status") == "canceled":
        new_id = _new_transaction(order, user, settings)["id"]

        def claim():
            q = (supabase.table("orders").update({"paddle_transaction_id": new_id})
                 .eq("id", order_id).eq("status", "pending"))
            q = q.eq("paddle_transaction_id", current) if current else q.is_("paddle_transaction_id", "null")
            return q.execute().data

        if db_call("Checkout", claim):
            current = new_id
        else:
            # Another tab got there first. Use its transaction; ours is never opened.
            current = own_order(supabase, order_id, user, ",paddle_transaction_id").get("paddle_transaction_id")
            if not current:
                raise HTTPException(status_code=409, detail="This order changed. Please try again.")

    return {
        "transaction_id": current,
        "client_token": settings.paddle_client_token,
        "environment": settings.paddle_environment,
        "customer_email": user.get("email") or None,
    }


def confirm(supabase: Client, order_id: str, user: dict, settings: Settings) -> dict:
    """Called after checkout closes. Asks Paddle rather than trusting the browser.
    409 means "not settled yet": the page keeps waiting."""
    order = own_order(supabase, order_id, user, ",paddle_transaction_id")
    if order["status"] == "paid":
        return {"order_id": order_id, "status": "paid"}
    if order["status"] == "refunded":
        raise HTTPException(status_code=410, detail="This order was refunded.")
    if not order.get("paddle_transaction_id"):
        raise HTTPException(status_code=409, detail="Payment has not started.")

    _require_paddle(settings)
    transaction = _paddle_request("GET", f"/transactions/{order['paddle_transaction_id']}", settings)
    if transaction.get("status") not in SETTLED_STATUSES:
        raise HTTPException(status_code=409, detail="Payment is not complete yet.")
    try:
        recorded = _record_payment(supabase, transaction, settings)
    except Exception as exc:
        logger.error("Could not record payment for order %s: %s", order_id, exc)
        raise HTTPException(status_code=500, detail="Payment received. Your sheet will appear in your library shortly.")
    return {"order_id": order_id, "status": (recorded or {}).get("status", "pending")}


# ──────────────────────────────────────────────
# Webhook
# ──────────────────────────────────────────────

def _verify_signature(raw_body: bytes, header: Optional[str], secret: str) -> bool:
    """Paddle-Signature: `ts=<unix>;h1=<hex hmac-sha256 of "ts:body">`."""
    if not header:
        return False
    parts = dict(p.split("=", 1) for p in header.split(";") if "=" in p)
    ts, h1 = parts.get("ts"), parts.get("h1")
    if not ts or not h1 or not ts.isdigit():
        return False
    if abs(time.time() - int(ts)) > WEBHOOK_TOLERANCE_SECONDS:
        return False
    signed = ts.encode() + b":" + raw_body
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, h1)


def _ends_access(adjustment: dict) -> bool:
    """A full refund or a chargeback. A partial refund keeps the sheet."""
    if adjustment.get("status") != "approved":
        return False
    if adjustment.get("action") == "chargeback":
        return True
    return adjustment.get("action") == "refund" and adjustment.get("type") != "partial"


def handle_webhook(raw_body: bytes, signature: Optional[str], supabase: Client, settings: Settings) -> dict:
    if not settings.paddle_webhook_secret:
        raise HTTPException(status_code=503, detail="Paddle webhook is not configured.")
    # Verify against the exact bytes received — re-serialising parsed JSON
    # changes whitespace/key order and breaks the HMAC.
    if not _verify_signature(raw_body, signature, settings.paddle_webhook_secret):
        raise HTTPException(status_code=401, detail="Invalid signature.")

    event = json.loads(raw_body)
    event_type = event.get("event_type")
    data = event.get("data") or {}
    try:
        if event_type in ("transaction.completed", "transaction.paid"):
            if not _record_payment(supabase, data, settings):
                # Someone paid and we cannot say for what. Needs a person.
                logger.error("PAYMENT WITHOUT ORDER: Paddle transaction %s, custom_data %s",
                             data.get("id"), data.get("custom_data"))

        # Both events: Paddle approves most live refunds at once, and then only
        # `created` is sent. `updated` is sent when approval came later.
        elif event_type in ("adjustment.created", "adjustment.updated") and _ends_access(data):
            changed = (supabase.table("orders")
                       .update({"status": "refunded", "refunded_at": data.get("updated_at") or data.get("created_at")})
                       .eq("paddle_transaction_id", data.get("transaction_id"))
                       .neq("status", "refunded").execute().data)
            logger.info("Refund on %s ended access to %s order(s)", data.get("transaction_id"), len(changed or []))
    except Exception as exc:
        # A 500 makes Paddle send it again, which is what recovers a lost write.
        logger.error("Paddle webhook %s failed: %s", event_type, exc)
        raise HTTPException(status_code=500, detail="Webhook processing failed.")
    return {"received": True}
