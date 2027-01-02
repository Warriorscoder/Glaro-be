"""Orders: a fixed copy of the stores, taken when the customer clicks Continue.

pending -> paid -> refunded, or pending -> expired after 7 days. What the
customer pays, sees and downloads all comes from that copy. Nothing that
happens to the stores or signals afterwards changes it.
"""

import csv
import io
import logging
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from uuid import UUID

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from supabase import Client

from models.requests import OrderRequest
from services.constants import SAMPLE_VIEWS_A_DAY, SAMPLES, SAMPLES_IN_FULL
from services.pricing import price_sheet
from services.store_search import count_stores, find_stores, freeze, sample_stores

logger = logging.getLogger(__name__)

# Customers never see Paddle's id or another copy of their own user id.
ORDER_FIELDS = (
    "id,name,filters,store_count,price_usd,amount_paid_usd,status,"
    "created_at,expires_at,paid_at,refunded_at"
)

CSV_COLUMNS = [
    "Store", "Website", "Country", "Niche", "Estimated size", "Products", "Average price (USD)",
    "Contact email", "Tools not found", "Opener", "Last checked",
]


def db_call(what: str, call: Callable[[], Any]) -> Any:
    try:
        return call()
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("%s failed: %s", what, exc)
        raise HTTPException(status_code=500, detail="Something went wrong. Please try again.")


def _with_status(order: dict) -> dict:
    """An unpaid order past its date is expired, whether or not anyone marked it."""
    if order["status"] == "pending" and order.get("expires_at"):
        if datetime.fromisoformat(order["expires_at"].replace("Z", "+00:00")) < datetime.now(timezone.utc):
            return {**order, "status": "expired"}
    return order


def active_signals(supabase: Client, picked: list[str]) -> dict[str, str]:
    """{slug: name} of every signal that is on. Refuses a picked one that is off."""
    signals = db_call("Signal list", lambda: (
        supabase.table("signals").select("slug,name").eq("is_active", True).execute().data)) or []
    names = {s["slug"]: s["name"] for s in signals}
    if any(s not in names for s in picked):
        raise HTTPException(status_code=400, detail="One of these signals is no longer available. Please choose again.")
    return names


def count(supabase: Client, req: OrderRequest) -> dict:
    """Live count and price. No price when there is nothing to sell."""
    active_signals(supabase, req.signals)
    n = db_call("Store count", lambda: count_stores(supabase, req))
    return {"count": n, "price_usd": price_sheet(n, req.require_contact) if n else None}


def _mask(email: Optional[str]) -> Optional[str]:
    if not email or "@" not in email:
        return None
    return email[0] + "•••@" + email.split("@", 1)[1]


def samples(supabase: Client, req: OrderRequest, user: dict) -> list[dict]:
    names = active_signals(supabase, req.signals)
    if not db_call("Sample limit", lambda: supabase.rpc("use_sample_view", {
            "p_user": user["id"], "p_limit": SAMPLE_VIEWS_A_DAY}).execute().data):
        raise HTTPException(status_code=429, detail="You have opened many samples today. Please try again tomorrow.")
    rows = freeze(db_call("Samples", lambda: sample_stores(supabase, req, SAMPLES)), req.signals, set(names))
    out = []
    for n, row in enumerate(rows):
        full = n < SAMPLES_IN_FULL
        out.append({**row, "contact_email": _mask(row["contact_email"]), "full": full,
                    "openers": {}, "opener": row["opener"] if full else None,
                    "evidence": row["evidence"] if full else {}})
    return out


def create_order(supabase: Client, req: OrderRequest, user: dict) -> dict:
    names = active_signals(supabase, req.signals)
    stores = db_call("Store search", lambda: find_stores(supabase, req))
    if not stores:
        raise HTTPException(status_code=400, detail="No stores match these filters.")
    rows = freeze(stores, req.signals, set(names))
    filters = {**req.dict(), "signal_names": names}

    try:
        order = supabase.rpc("create_order", {
            "p_user": user["id"], "p_email": user.get("email") or "", "p_filters": filters,
            "p_price": price_sheet(len(rows), req.require_contact), "p_rows": rows,
        }).execute().data
    except Exception as exc:
        if "TOO_MANY_ORDERS" in str(exc):
            raise HTTPException(status_code=429, detail="You have started many orders today. Please finish one, or try again tomorrow.")
        logger.error("Order creation failed: %s", exc)
        raise HTTPException(status_code=500, detail="Could not create the order. Please try again.")
    return {k: order.get(k) for k in ORDER_FIELDS.split(",")}


def own_order(supabase: Client, order_id: str, user: dict, extra: str = "") -> dict:
    """This customer's order, or 404. Every order route goes through here."""
    try:
        UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Order not found.")
    rows = db_call("Order lookup", lambda: (
        supabase.table("orders").select(ORDER_FIELDS + extra)
        .eq("id", order_id).eq("user_id", user["id"]).execute().data))
    if not rows:
        raise HTTPException(status_code=404, detail="Order not found.")
    return _with_status(rows[0])


def list_paid(supabase: Client, user: dict) -> list[dict]:
    return db_call("Library", lambda: (
        supabase.table("orders").select(ORDER_FIELDS).eq("user_id", user["id"])
        .eq("status", "paid").order("paid_at", desc=True).execute().data)) or []


def rename(supabase: Client, order_id: str, user: dict, name: str) -> dict:
    own_order(supabase, order_id, user)
    db_call("Rename", lambda: (
        supabase.table("orders").update({"name": name})
        .eq("id", order_id).eq("user_id", user["id"]).execute()))
    return {"id": order_id, "name": name}


def paid_rows(supabase: Client, order_id: str, user: dict) -> list[dict]:
    order = own_order(supabase, order_id, user)
    if order["status"] != "paid":
        raise HTTPException(status_code=403, detail="This sheet is not available.")
    rows: list[dict] = []
    while True:
        chunk = db_call("Order rows", lambda: (
            supabase.table("order_rows").select("store").eq("order_id", order_id)
            .order("position").range(len(rows), len(rows) + 999).execute().data)) or []
        rows.extend(r["store"] for r in chunk)
        if len(chunk) < 1000:
            break
    if len(rows) != order["store_count"]:
        # Never hand over a short sheet as if it were complete.
        logger.error("Order %s has %s rows, expected %s", order_id, len(rows), order["store_count"])
        raise HTTPException(status_code=500, detail="Could not load the full sheet. Please try again.")
    return rows


def _cell(value: Any) -> Any:
    """Store names come from strangers. A leading = + - @ would run as a formula."""
    if value is None:
        return ""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def export_csv(supabase: Client, order_id: str, user: dict) -> StreamingResponse:
    order = own_order(supabase, order_id, user)
    rows = paid_rows(supabase, order_id, user)
    return csv_response(rows, order["filters"].get("signal_names") or {}, f"glaro-{order_id[:8]}.csv")


def csv_response(rows: list[dict], names: dict[str, str], filename: str) -> StreamingResponse:
    stream = io.StringIO()
    # Excel needs this mark to read accented names correctly.
    stream.write("\ufeff")
    writer = csv.writer(stream)
    writer.writerow(CSV_COLUMNS)
    for r in rows:
        writer.writerow([_cell(v) for v in (
            r.get("store_name"), r.get("url"), r.get("country"), r.get("niche"),
            r.get("maturity_tier"), r.get("product_count"), r.get("avg_price_usd"),
            r.get("contact_email"), " | ".join(names.get(s, s) for s in r.get("signals") or []),
            r.get("opener"), (r.get("last_checked_at") or "")[:10],
        )])
    return StreamingResponse(
        iter([stream.getvalue()]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})
