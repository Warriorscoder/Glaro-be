"""Finds sellable stores for an order.

The only place that reads `stores` for customers, and it reads finished results
(migration 09) only. It does not care whether our scraper or a data provider
filled them in.
"""

from typing import Any, Optional

from supabase import Client

from services.constants import MARKETS

PAGE = 1000

COLUMNS = (
    "id,domain,url,name,country,niche,product_count,avg_price_usd,currency,maturity_tier,"
    "contact_email,current_signals,signal_evidence,openers,results_at"
)


def _matching(supabase: Client, filters: Any, columns: str, count: Optional[str] = None) -> Any:
    """The one definition of a match. Count, samples and orders all use it."""
    q = (supabase.table("stores").select(columns, count=count)
         .eq("status", "active").eq("hidden", False)
         .in_("country", filters.countries or MARKETS))
    # A store never worked out has NULL here, which neither test matches.
    if filters.match == "any":
        q = q.overlaps("current_signals", filters.signals)
    else:
        q = q.contains("current_signals", filters.signals)
    if filters.niches:
        q = q.in_("niche", filters.niches)
    if filters.maturity_tiers:
        q = q.in_("maturity_tier", filters.maturity_tiers)
    if filters.require_contact:
        q = q.not_.is_("contact_email", "null")
    return q


def count_stores(supabase: Client, filters: Any) -> int:
    """Counted in the database, so 1,000 rows is not a limit."""
    return _matching(supabase, filters, "id", "exact").limit(1).execute().count or 0


def sample_stores(supabase: Client, filters: Any, size: int) -> list[dict]:
    """The same few every time for the same filters. Ids are random, so these are
    ordinary matches, not picked to look good."""
    return _matching(supabase, filters, COLUMNS).order("id").limit(size).execute().data or []


def find_stores(supabase: Client, filters: Any) -> list[dict]:
    """Every matching store, not just the first 1,000."""
    rows: list[dict] = []
    while True:
        chunk = (_matching(supabase, filters, COLUMNS).order("domain")
                 .range(len(rows), len(rows) + PAGE - 1).execute().data) or []
        rows.extend(chunk)
        if len(chunk) < PAGE:
            return rows


def freeze(stores: list[dict], picked: list[str], active: set[str]) -> list[dict]:
    """What the customer receives for each store, best match first.

    Signals that are switched off are left out entirely.
    """
    rows = []
    for store in stores:
        missing = [s for s in store.get("current_signals") or [] if s in active]
        matched = [s for s in picked if s in missing]
        openers = {s: t for s, t in (store.get("openers") or {}).items() if s in missing}
        rows.append({
            "store_id": store["id"],
            "store_name": store.get("name") or store["domain"],
            "url": store.get("url"),
            "domain": store["domain"],
            "country": store.get("country"),
            "niche": store.get("niche"),
            "maturity_tier": store.get("maturity_tier"),
            "product_count": store.get("product_count"),
            "avg_price_usd": store.get("avg_price_usd"),
            "currency": store.get("currency"),
            "contact_email": store.get("contact_email"),
            "matched": matched,
            "signals": missing,
            "opener": next((openers[s] for s in matched if s in openers), None),
            "openers": openers,
            "evidence": {s: e for s, e in (store.get("signal_evidence") or {}).items() if s in missing},
            "last_checked_at": store.get("results_at"),
        })
    rows.sort(key=lambda r: (-len(r["matched"]), -len(r["signals"]), r["domain"]))
    return rows
