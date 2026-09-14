"""Paddle Billing checkout for one-off sheet purchases.

Flow: the backend creates a Paddle transaction priced by `services/pricing.py`
from the sheet's store count and filters (the client never sends an amount),
and the amount charged is snapshotted on `purchases.amount_usd`. The frontend
opens Paddle.js on that
transaction id, and the purchase is recorded twice over — by the synchronous
`confirm` call after checkout and by the signed webhook. Both paths are
idempotent on `purchases.payment_id` (UNIQUE), so whichever lands second is a
no-op.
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
from models.requests import PaddleConfirmRequest, PaddleTransactionRequest
from models.responses import PaddleTransactionResponse, VerificationResponse
from services.pricing import filters_from_sheet_key, price_sheet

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
# Purchases
# ──────────────────────────────────────────────

def _amount_paid_usd(transaction: dict) -> Optional[float]:
    """Pre-tax subtotal of a Paddle transaction, in dollars. Paddle sends
    totals as strings in minor units ("6600" = $66.00)."""
    subtotal = ((transaction.get("details") or {}).get("totals") or {}).get("subtotal")
    try:
        return round(int(subtotal) / 100, 2)
    except (TypeError, ValueError):
        return None


def _record_purchase(
    supabase: Client,
    user_id: str,
    sheet_id: str,
    transaction_id: str,
    amount_usd: Optional[float],
) -> None:
    """Insert a completed purchase once per Paddle transaction.

    Raises on a database failure so the caller can surface it — the webhook
    returns 500 and Paddle retries, which is what recovers a lost write.
    """
    existing = (
        supabase.table("purchases")
        .select("id")
        .eq("payment_id", transaction_id)
        .execute()
    )
    if existing.data:
        return
    try:
        supabase.table("purchases").insert(
            {
                "user_id": user_id,
                "sheet_id": sheet_id,
                "payment_id": transaction_id,
                "payment_method": "paddle",
                "status": "completed",
                # Snapshot: sheet prices are computed and change as inventory grows.
                "amount_usd": amount_usd,
            }
        ).execute()
    except Exception as e:
        # Confirm and webhook can race past the select above; the UNIQUE
        # constraint on payment_id turns the loser into a duplicate-key error.
        if "duplicate" in str(e).lower() or "23505" in str(e):
            return
        raise


# ──────────────────────────────────────────────
# Checkout
# ──────────────────────────────────────────────

async def create_paddle_transaction(
    req: PaddleTransactionRequest,
    user: dict,
    supabase: Client,
    settings: Settings,
) -> PaddleTransactionResponse:
    _require_paddle(settings)
    if not settings.paddle_product_id:
        raise HTTPException(status_code=503, detail="Paddle product is not configured.")

    try:
        res = (
            supabase.table("sheets")
            .select("id,query_hash,description,total_rows")
            .eq("id", req.sheet_id)
            .execute()
        )
    except Exception as e:
        logger.error(f"Sheet lookup failed for {req.sheet_id}: {e}")
        raise HTTPException(status_code=500, detail="Could not load the sheet.")
    if not res.data:
        raise HTTPException(status_code=404, detail="Sheet not found.")

    sheet = res.data[0]
    total_rows = sheet.get("total_rows") or 0
    if total_rows == 0:
        raise HTTPException(status_code=400, detail="This sheet has no stores.")
    # Same function the preview used, fed the filters encoded in the sheet key,
    # so the checkout total matches what /query showed.
    price_usd = price_sheet(total_rows, *filters_from_sheet_key(sheet.get("query_hash")))
    description = sheet.get("description") or f"{total_rows} qualified store(s)"

    transaction = _paddle_request(
        "POST",
        "/transactions",
        settings,
        {
            "items": [
                {
                    "quantity": 1,
                    # Non-catalog price: sheets are priced individually, so the
                    # price lives on the transaction, attached to one product.
                    "price": {
                        "product_id": settings.paddle_product_id,
                        "name": "Glaro lead sheet",
                        "description": description[:500],
                        "unit_price": {
                            "amount": str(int(price_usd) * 100),
                            "currency_code": "USD",
                        },
                        # Exclusive of tax: the formula price is what we net in
                        # every country, and Paddle adds tax on top at checkout —
                        # matching "plus applicable tax" on the site and /preview,
                        # and purchases.amount_usd (the pre-tax subtotal).
                        "tax_mode": "external",
                        # A purchase is exactly one sheet. Paddle defaults to
                        # 1–100 and shows a +/- stepper, which would let a buyer
                        # pay for several copies of a sheet they receive once.
                        # min == max hides the stepper.
                        "quantity": {"minimum": 1, "maximum": 1},
                    },
                }
            ],
            # Read back by confirm and the webhook to attribute the payment.
            "custom_data": {"sheet_id": req.sheet_id, "user_id": user["id"]},
        },
    )

    return PaddleTransactionResponse(
        transaction_id=transaction["id"],
        client_token=settings.paddle_client_token,
        environment=settings.paddle_environment,
        customer_email=user.get("email") or None,
    )


async def confirm_paddle_transaction(
    req: PaddleConfirmRequest,
    user: dict,
    supabase: Client,
    settings: Settings,
) -> VerificationResponse:
    """Called by the frontend after `checkout.completed`. Verifies the
    transaction with Paddle rather than trusting the browser event."""
    _require_paddle(settings)

    transaction = _paddle_request("GET", f"/transactions/{req.transaction_id}", settings)
    status = transaction.get("status")
    custom = transaction.get("custom_data") or {}

    if status not in SETTLED_STATUSES:
        raise HTTPException(status_code=409, detail=f"Payment not completed. Status: {status}")
    if custom.get("user_id") != user["id"]:
        raise HTTPException(status_code=403, detail="Payment does not belong to this user.")
    if custom.get("sheet_id") != req.sheet_id:
        raise HTTPException(status_code=400, detail="Sheet ID mismatch.")

    try:
        _record_purchase(
            supabase, user["id"], req.sheet_id, req.transaction_id, _amount_paid_usd(transaction)
        )
    except Exception as e:
        logger.error(f"Failed to record Paddle purchase {req.transaction_id}: {e}")
        raise HTTPException(
            status_code=500,
            detail="Payment received but not yet recorded. It will appear in your library shortly.",
        )

    return VerificationResponse(
        success=True,
        message="Payment verified successfully.",
        sheet_id=req.sheet_id,
    )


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


async def handle_paddle_webhook(
    raw_body: bytes,
    signature: Optional[str],
    supabase: Client,
    settings: Settings,
) -> dict:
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
            custom = data.get("custom_data") or {}
            if custom.get("user_id") and custom.get("sheet_id"):
                _record_purchase(
                    supabase, custom["user_id"], custom["sheet_id"], data["id"], _amount_paid_usd(data)
                )
            else:
                logger.warning(f"Paddle {event_type} {data.get('id')} has no sheet custom_data; ignored")

        elif event_type == "adjustment.updated":
            # A refund is final once approved. Downloads gate on
            # status="completed", so this revokes access.
            if data.get("action") == "refund" and data.get("status") == "approved":
                supabase.table("purchases").update({"status": "refunded"}).eq(
                    "payment_id", data.get("transaction_id")
                ).execute()
    except Exception as e:
        logger.error(f"Paddle webhook {event_type} failed: {e}")
        raise HTTPException(status_code=500, detail="Webhook processing failed.")

    return {"received": True}
