"""Auth-gated sheet export.

Replaces the dataset_leads -> leads path. A sheet row is a store, once, and the
CSV carries the evidence and the opener because those are what the product is
sold on — a buyer should be able to spot-check three rows and trust the rest.
"""

import csv
import io
import logging
from typing import Any

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from supabase import Client

logger = logging.getLogger(__name__)

# Ordered the way a buyer reads a row: who the store is, why it qualifies,
# what to say, how to reach them.
CSV_COLUMNS = [
    "store_name", "url", "country", "niche",
    "maturity_tier", "product_count", "avg_price_usd", "currency",
    "contact_email", "contact_source",
    "signals", "signal_count", "angle", "evidence",
    "last_checked_at",
]

STORE_FIELDS = (
    "id,name,url,domain,country,niche,product_count,avg_price_usd,currency,"
    "maturity_tier,contact_email,contact_source,last_checked_at"
)


def _assert_purchased(supabase: Client, sheet_id: str, user_id: str) -> None:
    try:
        res = (
            supabase.table("purchases")
            .select("id")
            .eq("user_id", user_id)
            .eq("sheet_id", sheet_id)
            .eq("status", "completed")
            .execute()
        )
    except Exception as exc:
        logger.error("Purchase check failed for sheet %s: %s", sheet_id, exc)
        raise HTTPException(status_code=500, detail="Database error.")

    if not res.data:
        raise HTTPException(status_code=403, detail="You have not purchased this sheet.")


def _flatten_evidence(evidence: Any) -> str:
    """Evidence as one readable cell: what we checked, and what we saw."""
    if not isinstance(evidence, dict):
        return ""
    parts = []
    for slug, payload in sorted(evidence.items()):
        if not isinstance(payload, dict):
            continue
        detail = (
            payload.get("checked_vendors")
            or payload.get("faults")
            or payload.get("source")
            or payload.get("caveat")
        )
        if isinstance(detail, list):
            detail = ", ".join(str(d) for d in detail)
        if detail:
            parts.append(f"{slug}: {detail}")
        elif payload.get("blog_article_count") is not None:
            parts.append(f"{slug}: {payload['blog_article_count']} articles in sitemap")
    return " ;; ".join(parts)


async def stream_csv(sheet_id: str, user_id: str, supabase: Client) -> StreamingResponse:
    """Stream a purchased sheet as CSV."""
    _assert_purchased(supabase, sheet_id, user_id)

    try:
        rows_res = (
            supabase.table("sheet_rows")
            .select("store_id,signals,evidence,angle")
            .eq("sheet_id", sheet_id)
            .execute()
        )
    except Exception as exc:
        logger.error("Sheet row fetch failed for %s: %s", sheet_id, exc)
        raise HTTPException(status_code=500, detail="Database error building CSV.")

    rows = rows_res.data or []
    if not rows:
        raise HTTPException(status_code=404, detail="This sheet has no rows.")

    stores: dict[str, dict] = {}
    ids = [r["store_id"] for r in rows]
    for start in range(0, len(ids), 200):
        try:
            res = (
                supabase.table("stores")
                .select(STORE_FIELDS)
                .in_("id", ids[start:start + 200])
                .execute()
            )
        except Exception as exc:
            logger.error("Store fetch failed for sheet %s: %s", sheet_id, exc)
            raise HTTPException(status_code=500, detail="Database error building CSV.")
        for store in res.data or []:
            stores[store["id"]] = store

    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(CSV_COLUMNS)

    for row in rows:
        store = stores.get(row["store_id"]) or {}
        signals = row.get("signals") or []
        writer.writerow([
            store.get("name") or store.get("domain") or "",
            store.get("url") or "",
            store.get("country") or "",
            store.get("niche") or "",
            store.get("maturity_tier") or "",
            store.get("product_count") if store.get("product_count") is not None else "",
            store.get("avg_price_usd") if store.get("avg_price_usd") is not None else "",
            store.get("currency") or "",
            store.get("contact_email") or "",
            store.get("contact_source") or "",
            " | ".join(signals),
            len(signals),
            row.get("angle") or "",
            _flatten_evidence(row.get("evidence")),
            store.get("last_checked_at") or "",
        ])

    stream.seek(0)
    return StreamingResponse(
        iter([stream.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="sheet-{sheet_id[:8]}.csv"'},
    )


async def get_user_purchases(user_id: str, supabase: Client) -> list:
    """Completed purchases with their sheet metadata."""
    try:
        res = (
            supabase.table("purchases")
            .select("id,sheet_id,payment_method,amount_usd,created_at,name,"
                    "sheets(niche,country,signal_slugs,total_rows)")
            .eq("user_id", user_id)
            .eq("status", "completed")
            .order("created_at", desc=True)
            .execute()
        )
    except Exception as exc:
        logger.error("Purchase fetch failed for user %s: %s", user_id, exc)
        raise HTTPException(status_code=500, detail="Database error.")

    out = []
    for row in res.data or []:
        sheet = row.get("sheets") or {}
        out.append({
            "id": row["id"],
            "sheet_id": row.get("sheet_id"),
            "name": row.get("name"),
            "niche": sheet.get("niche"),
            "country": sheet.get("country"),
            "signals": sheet.get("signal_slugs") or [],
            "total_rows": sheet.get("total_rows") or 0,
            # What was paid, not the sheet's current (computed) price.
            "price_usd": row.get("amount_usd"),
            "payment_method": row.get("payment_method"),
            "purchase_date": row.get("created_at"),
        })
    return out


async def rename_purchase(
    purchase_id: str, user_id: str, name: str, supabase: Client
) -> dict:
    try:
        res = (
            supabase.table("purchases")
            .update({"name": name})
            .eq("id", purchase_id)
            .eq("user_id", user_id)
            .execute()
        )
    except Exception as exc:
        logger.error("Rename failed for purchase %s: %s", purchase_id, exc)
        raise HTTPException(status_code=500, detail="Database error.")

    if not res.data:
        raise HTTPException(status_code=404, detail="Purchase not found.")
    return {"message": "Renamed.", "name": name}


async def get_purchase_rows(purchase_id: str, user_id: str, supabase: Client) -> list:
    """Rows of a purchased sheet, for previewing in-app before download."""
    try:
        purchase = (
            supabase.table("purchases")
            .select("sheet_id")
            .eq("id", purchase_id)
            .eq("user_id", user_id)
            .eq("status", "completed")
            .execute()
        )
    except Exception as exc:
        logger.error("Purchase lookup failed for %s: %s", purchase_id, exc)
        raise HTTPException(status_code=500, detail="Database error.")

    if not purchase.data:
        raise HTTPException(status_code=404, detail="Purchase not found.")

    sheet_id = purchase.data[0]["sheet_id"]
    try:
        rows = (
            supabase.table("sheet_rows")
            .select("store_id,signals,evidence,angle")
            .eq("sheet_id", sheet_id)
            .execute()
        ).data or []
        if not rows:
            return []
        stores = (
            supabase.table("stores")
            .select(STORE_FIELDS)
            .in_("id", [r["store_id"] for r in rows])
            .execute()
        ).data or []
    except Exception as exc:
        logger.error("Purchase rows failed for %s: %s", purchase_id, exc)
        raise HTTPException(status_code=500, detail="Database error.")

    by_id = {s["id"]: s for s in stores}
    return [{**(by_id.get(r["store_id"]) or {}), **r} for r in rows]
