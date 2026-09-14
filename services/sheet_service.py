"""Sheet assembly — replaces leads_service.py.

A sheet is the product: a short, qualified list of stores, each with a contact
address, an opener, and the evidence behind the claim. This module builds one
from stores already in the database, without re-scraping.

Two things differ from the old dataset assembly it replaces:

  * **A row is a store, once.** The old model wrote one lead per matched signal,
    so a store with 15 signals became 15 rows and inflated the count the product
    was priced on.
  * **Qualification is weighted, not counted.** Measured across 127 scraped
    stores, 96% carried at least one gap and `no_loyalty_program` alone fired on
    88% — counting gaps equally qualifies the whole market. Scoring weights
    scarce, high-value gaps above near-universal ones.
"""

import logging
from typing import Any, Optional

from fastapi import HTTPException
from supabase import Client

from models.requests import SheetQuery
from services.pricing import price_sheet
from services.scraper_bridge import (
    MIN_SIGNAL_SCORE,
    build_angle,
    signal_score,
    summarize_evidence,
)

logger = logging.getLogger(__name__)

PREVIEW_LIMIT = 10
MAX_ROWS = 2000

# Columns needed to assemble a row. Never select "*": store_observations
# carries a large JSONB fingerprint and pulling it per row is expensive.
OBSERVATION_COLUMNS = "store_id,observed_at,signals,signal_detail,attributes"
STORE_COLUMNS = (
    "id,domain,url,name,country,niche,status,product_count,avg_price,"
    "avg_price_usd,currency,maturity_tier,maturity_score,contact_email,"
    "contact_source,last_checked_at"
)


def _latest_observations(supabase: Client, store_ids: list[str]) -> dict[str, dict]:
    """Most recent observation per store, keyed by store_id."""
    if not store_ids:
        return {}
    latest: dict[str, dict] = {}
    # Chunked to stay inside PostgREST's URL length limit on .in_()
    for start in range(0, len(store_ids), 200):
        chunk = store_ids[start:start + 200]
        try:
            res = (
                supabase.table("store_observations")
                .select(OBSERVATION_COLUMNS)
                .in_("store_id", chunk)
                .order("observed_at", desc=True)
                .execute()
            )
        except Exception as exc:
            logger.error("Observation fetch failed: %s", exc)
            raise HTTPException(status_code=500, detail="Database error loading signals.")
        for row in res.data or []:
            latest.setdefault(row["store_id"], row)
    return latest


def _query_stores(supabase: Client, query: "SheetQuery") -> list[dict]:
    q = supabase.table("stores").select(STORE_COLUMNS).eq("status", "active")

    if query.countries:
        q = q.in_("country", query.countries)
    if query.niches:
        q = q.in_("niche", query.niches)
    if query.require_contact:
        q = q.not_.is_("contact_email", "null")
    if query.maturity_tiers:
        q = q.in_("maturity_tier", query.maturity_tiers)

    try:
        return (q.limit(MAX_ROWS).execute().data) or []
    except Exception as exc:
        logger.error("Store query failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error loading stores.")


def build_rows(supabase: Client, query: "SheetQuery") -> list[dict[str, Any]]:
    """Qualified sheet rows, highest-scoring first."""
    stores = _query_stores(supabase, query)
    observations = _latest_observations(supabase, [s["id"] for s in stores])
    min_score = query.min_score if query.min_score is not None else MIN_SIGNAL_SCORE

    rows: list[dict[str, Any]] = []
    for store in stores:
        obs = observations.get(store["id"])
        if not obs:
            continue

        detail = obs.get("signal_detail") or {}
        attributes = obs.get("attributes") or {}
        if not detail:
            continue

        # A named signal filter means the buyer asked for that gap specifically.
        if query.signals and not any(s in detail for s in query.signals):
            continue

        score = signal_score(detail)
        if score < min_score:
            continue

        record = {
            "store_name": store.get("name"),
            "url": store.get("url"),
            "product_count": store.get("product_count"),
            "avg_price_usd": store.get("avg_price_usd"),
        }
        rows.append({
            "store_id": store["id"],
            "store_name": store.get("name") or store["domain"],
            "url": store.get("url"),
            "domain": store.get("domain"),
            "country": store.get("country"),
            "niche": store.get("niche"),
            "maturity_tier": store.get("maturity_tier"),
            "maturity_score": store.get("maturity_score"),
            "product_count": store.get("product_count"),
            "avg_price_usd": store.get("avg_price_usd"),
            "currency": store.get("currency"),
            "contact_email": store.get("contact_email"),
            "contact_source": store.get("contact_source"),
            "signals": sorted(detail.keys()),
            "signal_count": len(detail),
            "signal_score": score,
            "evidence": summarize_evidence(detail),
            "angle": build_angle(detail, attributes, record),
            "last_checked_at": store.get("last_checked_at"),
        })

    rows.sort(key=lambda r: (-r["signal_score"], r["domain"] or ""))
    return rows


def sheet_key(query: "SheetQuery") -> str:
    return "-".join([
        "+".join(sorted(query.niches)) or "all",
        "+".join(sorted(query.countries)) or "all",
        "+".join(sorted(query.signals)) or "all",
        f"s{query.min_score if query.min_score is not None else MIN_SIGNAL_SCORE}",
        # Tiers are validated and sorted on SheetQuery, so the key is stable.
        "+".join(query.maturity_tiers) or "any",
        "contact" if query.require_contact else "nocontact",
    ]).lower()


def get_or_create_sheet(
    supabase: Client, query: "SheetQuery", total_rows: int
) -> Optional[dict]:
    """Persist the sheet definition so it can be purchased and downloaded."""
    key = sheet_key(query)
    now_payload = {
        "niche": query.niches[0] if len(query.niches) == 1 else None,
        "country": query.countries[0] if len(query.countries) == 1 else None,
        "signal_slugs": sorted(query.signals),
        "query_hash": key,
        "total_rows": total_rows,
        "description": _describe(query, total_rows),
    }
    try:
        existing = supabase.table("sheets").select("*").eq("query_hash", key).execute()
        if existing.data:
            sheet = existing.data[0]
            supabase.table("sheets").update({
                "total_rows": total_rows,
                "description": now_payload["description"],
            }).eq("id", sheet["id"]).execute()
            return {**sheet, "total_rows": total_rows}
        res = supabase.table("sheets").insert(now_payload).execute()
        return (res.data or [None])[0]
    except Exception as exc:
        logger.error("Sheet upsert failed for %s: %s", key, exc)
        return None


def _describe(query: "SheetQuery", total: int) -> str:
    bits = [f"{total} qualified store(s)"]
    if query.niches:
        bits.append(", ".join(query.niches))
    if query.countries:
        bits.append("in " + ", ".join(query.countries))
    if query.signals:
        bits.append("missing " + ", ".join(s.replace("no_", "").replace("_", " ")
                                           for s in query.signals))
    if query.require_contact:
        bits.append("with a contact address")
    return " · ".join(bits)


async def get_preview(supabase: Client, query: "SheetQuery") -> dict:
    """Preview rows plus pricing. Persists the sheet when asked, for checkout."""
    rows = build_rows(supabase, query)

    sheet = None
    if query.persist:
        sheet = get_or_create_sheet(supabase, query, len(rows))

    return {
        "sheet_id": (sheet or {}).get("id"),
        "items": rows[:PREVIEW_LIMIT],
        "total_count": len(rows),
        # Computed, never stored: checkout reprices from the sheet the same way.
        "price_usd": price_sheet(len(rows), query.require_contact, query.maturity_tiers),
        "niches": query.niches,
        "countries": query.countries,
        "signals": query.signals,
    }
