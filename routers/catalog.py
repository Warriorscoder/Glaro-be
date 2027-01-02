"""
Public catalog endpoints for filter options (no admin auth).
"""

from fastapi import APIRouter, Depends
from supabase import Client

from dependencies import get_supabase
from services.constants import MARKETS, NICHES
from services.order_service import db_call

router = APIRouter(prefix="/api", tags=["Catalog"])


@router.get("/catalog")
def get_catalog(supabase: Client = Depends(get_supabase)):
    """Everything the finder and the website offer, with live store counts."""
    counts = db_call("Catalog", lambda: supabase.rpc("catalog_counts", {}).execute().data)
    return {
        "niches": [n for n in NICHES if counts["niches"].get(n)],
        "countries": MARKETS,
        "signals": _active_signals(supabase),
        "total_stores": counts["total"],
        "niche_counts": counts["niches"],
        "country_counts": counts["countries"],
    }


@router.get("/signals")
def get_signals_catalog(supabase: Client = Depends(get_supabase)):
    """Signals that are switched on, for the website and the signal guide."""
    return _active_signals(supabase)


def _active_signals(supabase: Client) -> list[dict]:
    """Texts, and how many sellable stores each applies to."""
    signals = db_call("Signals", lambda: (
        supabase.table("signals")
        .select("id,slug,name,group_name,what_it_means,what_to_sell,limits")
        .eq("is_active", True).order("group_name").order("name").execute().data)) or []
    counts = {r["slug"]: r for r in db_call("Signal counts", lambda: (
        supabase.rpc("signal_counts", {}).execute().data)) or []}
    out = []
    for s in signals:
        c = counts.get(s["slug"]) or {}
        share = round(100 * c["stores"] / c["total"]) if c.get("total") else None
        # `description` is what the current pages read.
        out.append({**s, "description": s["what_it_means"], "stores": c.get("stores", 0), "share_pct": share})
    return out
