"""Admin API. Every route needs `get_current_admin`."""

import logging
import random
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from supabase import Client

from dependencies import get_current_admin, get_supabase
from models.requests import AdminAdd, OrderRequest, SignalLabelRequest, SignalUpdate, StoreUpdate
from services import order_service
from services.constants import MARKETS, STORE_FRESHNESS_DAYS
from services.order_service import db_call
from services.store_search import find_stores, freeze

router = APIRouter(prefix="/api/admin", tags=["Admin"])
logger = logging.getLogger(__name__)

PAGE_SIZE = 50


def _refusal(exc: Exception, messages: dict[str, tuple[int, str]]) -> HTTPException:
    """Turn a rule enforced inside the database into a clear message."""
    for code, (http_status, detail) in messages.items():
        if code in str(exc):
            return HTTPException(status_code=http_status, detail=detail)
    logger.error("Database rule call failed: %s", exc)
    return HTTPException(status_code=500, detail="Database error.")


# ── Overview ─────────────────────────────────────────────────────────────────

@router.get("/overview")
def overview(admin: dict = Depends(get_current_admin), supabase: Client = Depends(get_supabase)):
    """What needs attention. A number that cannot be read is an error, never 0."""
    def count(**filters) -> int:
        q = supabase.table("stores").select("id", count="exact").limit(1)
        for key, value in filters.items():
            q = q.eq(key, value)
        return q.execute().count or 0

    cutoff = (datetime.now(timezone.utc) - timedelta(days=STORE_FRESHNESS_DAYS)).isoformat()

    def load() -> dict:
        orders = supabase.rpc("admin_list_orders", {
            "p_search": "", "p_status": None, "p_page": 1, "p_size": 5}).execute().data
        runs = (supabase.table("scheduled_runs")
                .select("id,job,status,checks_status,started_at,completed_at,credits_used,error")
                .order("started_at", desc=True).limit(1).execute().data)
        catalog = supabase.rpc("catalog_counts", {}).execute().data
        return {
            "sellable_stores": catalog["total"],
            "by_country": catalog["countries"],
            "by_niche": catalog["niches"],
            "active_stores": count(status="active"),
            "hidden_stores": count(status="active", hidden=True),
            "stale_stores": (supabase.table("stores").select("id", count="exact")
                             .eq("status", "active").eq("hidden", False)
                             .or_(f"last_checked_at.is.null,last_checked_at.lt.{cutoff}")
                             .limit(1).execute().count or 0),
            "with_contact": (supabase.table("stores").select("id", count="exact")
                             .eq("status", "active").eq("hidden", False).in_("country", MARKETS)
                             .not_.is_("current_signals", "null").not_.is_("contact_email", "null")
                             .limit(1).execute().count or 0),
            "freshness_days": STORE_FRESHNESS_DAYS,
            "paid_orders": orders["paid_orders"],
            "revenue_usd": orders["revenue_usd"],
            "recent_orders": orders["items"],
            "last_run": (runs or [None])[0],
        }
    return db_call("Overview", load)


# ── Stores ───────────────────────────────────────────────────────────────────

STORE_LIST_FIELDS = (
    "id,domain,url,name,country,niche,status,maturity_tier,maturity_score,"
    "product_count,avg_price_usd,currency,contact_email,contact_source,last_checked_at,"
    "current_signals,hidden,hidden_reason,hidden_by,niche_locked,country_locked"
)


@router.get("/stores")
def list_stores(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
    country: Optional[str] = None,
    niche: Optional[str] = None,
    maturity: Optional[str] = None,
    status_filter: Optional[str] = Query(None, alias="status"),
    has_contact: Optional[bool] = None,
    hidden: Optional[bool] = None,
    search: Optional[str] = None,
    page: int = 1,
    page_size: int = 50,
):
    page = max(1, page)
    page_size = min(max(1, page_size), 200)
    start = (page - 1) * page_size

    try:
        q = supabase.table("stores").select(STORE_LIST_FIELDS, count="exact")
        if country:
            q = q.eq("country", country)
        if niche:
            q = q.eq("niche", niche)
        if maturity:
            q = q.eq("maturity_tier", maturity)
        if status_filter:
            q = q.eq("status", status_filter)
        if has_contact is True:
            q = q.not_.is_("contact_email", "null")
        elif has_contact is False:
            q = q.is_("contact_email", "null")
        if hidden is not None:
            q = q.eq("hidden", hidden)
        if search:
            q = q.ilike("domain", f"%{search}%")
        res = q.order("last_checked_at", desc=True).order("id").range(start, start + page_size - 1).execute()
    except Exception as exc:
        logger.error("Store list failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error loading stores.")

    return {"items": res.data or [], "total": res.count or 0, "page": page, "page_size": page_size}


@router.patch("/stores/{store_id}")
def update_store(
    store_id: UUID,
    payload: StoreUpdate,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Correct a store or hide it. Locked, so later scans leave it alone.
    Orders already made are not affected."""
    change: dict = {}
    if payload.niche:
        change.update(niche=payload.niche, niche_locked=True)
    if payload.country:
        change.update(country=payload.country, country_locked=True)
    if payload.hidden is not None:
        change.update(hidden=payload.hidden, hidden_by="admin",
                      hidden_reason="hidden_by_admin" if payload.hidden else None)
    if not change:
        raise HTTPException(status_code=422, detail="Nothing to change.")
    rows = db_call("Store update", lambda: (
        supabase.table("stores").update(change).eq("id", str(store_id)).execute().data))
    if not rows:
        raise HTTPException(status_code=404, detail="Store not found.")
    return {k: rows[0].get(k) for k in STORE_LIST_FIELDS.split(",")}


@router.get("/stores/{store_id}")
def store_detail(
    store_id: str,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Store plus its observation history, evidence, and change log."""
    try:
        store_res = supabase.table("stores").select("*").eq("id", store_id).execute()
    except Exception as exc:
        logger.error("Store fetch failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")
    if not store_res.data:
        raise HTTPException(status_code=404, detail="Store not found.")

    # The fingerprint is large JSONB — fetch it only for the newest observation.
    try:
        timeline = (supabase.table("store_observations")
                    .select("id,observed_at,signals,signal_detail,attributes,"
                            "fetch_quality,detector_version,scraper_version")
                    .eq("store_id", store_id)
                    .order("observed_at", desc=True).limit(25).execute().data) or []
        changes = (supabase.table("store_changes")
                   .select("change_type,vendor,detected_at")
                   .eq("store_id", store_id)
                   .order("detected_at", desc=True).limit(50).execute().data) or []
        labels = (supabase.table("signal_labels")
                  .select("signal_slug,verdict,note,labelled_at")
                  .eq("store_id", store_id).execute().data) or []
    except Exception as exc:
        logger.error("Store detail failed for %s: %s", store_id, exc)
        raise HTTPException(status_code=500, detail="Database error.")

    return {
        "store": store_res.data[0],
        "observations": timeline,
        "changes": changes,
        "labels": {row["signal_slug"]: row for row in labels},
    }


@router.get("/stores/{store_id}/fingerprint")
def store_fingerprint(
    store_id: str,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """The raw detection record. Separate endpoint because it is large."""
    try:
        res = (supabase.table("store_observations").select("fingerprint,observed_at")
               .eq("store_id", store_id)
               .order("observed_at", desc=True).limit(1).execute())
    except Exception as exc:
        logger.error("Fingerprint fetch failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")
    if not res.data:
        raise HTTPException(status_code=404, detail="No observation for this store.")
    return res.data[0]


# ── Review — the labelling loop ──────────────────────────────────────────────

def _all_rows(query) -> list[dict]:
    """Every row, in pages: Supabase returns at most 1,000 at a time. `query` is
    a function, because a query object cannot be sent twice."""
    rows: list[dict] = []
    while True:
        chunk = query().range(len(rows), len(rows) + 999).execute().data or []
        rows += chunk
        if len(chunk) < 1000:
            return rows


@router.get("/review/queue")
def review_queue(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
    order: Literal["newest", "random"] = "newest",
    limit: int = Query(25, ge=1, le=100),
):
    """Sellable stores with signals nobody has judged yet. Use `random` to measure
    how often we are right: a hand-picked list cannot."""
    def load():
        names = {r["slug"]: r["name"] for r in (
            supabase.table("signals").select("slug,name").eq("is_active", True).execute().data or [])}
        judged = {(r["store_id"], r["signal_slug"]) for r in _all_rows(
            lambda: supabase.table("signal_labels").select("store_id,signal_slug").order("store_id").order("signal_slug"))}
        stores = _all_rows(lambda: (
            supabase.table("stores")
            .select("id,domain,url,name,country,niche,current_signals,signal_evidence,results_at")
            .eq("status", "active").eq("hidden", False).in_("country", MARKETS)
            .order("results_at", desc=True).order("id")))
        return names, judged, stores

    names, judged, stores = db_call("Review queue", load)
    items = []
    for s in stores:
        waiting = [x for x in s.get("current_signals") or [] if x in names and (s["id"], x) not in judged]
        if waiting:
            items.append({k: s.get(k) for k in ("id", "domain", "url", "name", "country", "niche", "results_at")}
                         | {"signals": waiting, "evidence": {x: (s.get("signal_evidence") or {}).get(x) for x in waiting}})
    total = len(items)
    items = random.sample(items, min(limit, total)) if order == "random" else items[:limit]
    return {"items": items, "waiting_stores": total, "reviewed_stores": len({j[0] for j in judged}),
            "signal_names": names}


@router.post("/review/{store_id}")
def submit_label(
    store_id: str,
    payload: SignalLabelRequest,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Record a judgement. Re-labelling the same signal overwrites."""
    if payload.verdict not in ("correct", "incorrect", "unclear"):
        raise HTTPException(status_code=400, detail="verdict must be correct, incorrect or unclear.")
    known = db_call("Signal list", lambda: supabase.table("signals").select("slug").execute().data) or []
    if payload.signal_slug not in {r["slug"] for r in known}:
        raise HTTPException(status_code=400, detail="Unknown signal.")

    try:
        supabase.table("signal_labels").upsert({
            "store_id": store_id,
            "signal_slug": payload.signal_slug,
            "verdict": payload.verdict,
            "note": payload.note,
            "labelled_by": admin.get("id"),
            "labelled_at": datetime.now(timezone.utc).isoformat(),
        }, on_conflict="store_id,signal_slug").execute()
    except Exception as exc:
        logger.error("Label write failed for %s/%s: %s", store_id, payload.signal_slug, exc)
        raise HTTPException(status_code=500, detail="Database error saving label.")

    return {"message": "Recorded.", "store_id": store_id, "signal_slug": payload.signal_slug}


@router.get("/review/accuracy")
def review_accuracy(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Per-signal precision from human labels.

    Precision is the number that matters, not recall: missing a store costs
    nothing, but a wrong claim is a wasted email and — because evidence ships
    with every row — a visible error the buyer can catch.
    """
    try:
        labels = _all_rows(lambda: supabase.table("signal_labels").select("signal_slug,verdict")
                           .order("store_id").order("signal_slug"))
    except Exception as exc:
        logger.error("Accuracy query failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")

    tally: dict[str, dict[str, int]] = {}
    for row in labels:
        bucket = tally.setdefault(row["signal_slug"], {"correct": 0, "incorrect": 0, "unclear": 0})
        verdict = row.get("verdict")
        if verdict in bucket:
            bucket[verdict] += 1

    out = []
    for slug in sorted(tally):
        counts = tally.get(slug, {"correct": 0, "incorrect": 0, "unclear": 0})
        decided = counts["correct"] + counts["incorrect"]
        out.append({
            "slug": slug,
            "labelled": decided + counts["unclear"],
            "correct": counts["correct"],
            "incorrect": counts["incorrect"],
            "unclear": counts["unclear"],
            "precision": round(counts["correct"] / decided, 3) if decided else None,
            # Below this many judgements a precision figure is noise.
            "sufficient_sample": decided >= 5,
        })
    return {"signals": out, "total_labels": len(labels)}


# ── Sheets ───────────────────────────────────────────────────────────────────

@router.post("/sheets/preview")
def sheet_preview(req: OrderRequest, admin: dict = Depends(get_current_admin),
                  supabase: Client = Depends(get_supabase)):
    """What a customer would get for these filters. Creates no order."""
    names = order_service.active_signals(supabase, req.signals)
    rows = freeze(db_call("Store search", lambda: find_stores(supabase, req)), req.signals, set(names))
    return {**order_service.count(supabase, req), "items": rows[:50],
            # Repeated openers make a sheet read like a mail merge.
            "distinct_openers": len({r["opener"] for r in rows if r["opener"]})}


@router.post("/sheets/export.csv")
def sheet_export(req: OrderRequest, admin: dict = Depends(get_current_admin),
                 supabase: Client = Depends(get_supabase)):
    """The same file a customer would download."""
    names = order_service.active_signals(supabase, req.signals)
    rows = freeze(db_call("Store search", lambda: find_stores(supabase, req)), req.signals, set(names))
    if not rows:
        raise HTTPException(status_code=400, detail="No stores match these filters.")
    return order_service.csv_response(rows, names, "glaro-admin.csv")


# ── Changes ──────────────────────────────────────────────────────────────────

@router.get("/changes")
def list_changes(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
    change_type: Optional[str] = None,
    vendor: Optional[str] = None,
    limit: int = 100,
):
    """Apps installed or removed, newest first."""
    # Counted only after two scans agree; internal, not sold.
    try:
        q = supabase.table("store_changes").select("*").order("detected_at", desc=True)
        if change_type:
            q = q.eq("change_type", change_type)
        if vendor:
            q = q.eq("vendor", vendor)
        changes = q.limit(min(limit, 500)).execute().data or []
        stores = (supabase.table("stores").select("id,domain,name,country,niche,contact_email")
                  .in_("id", [c["store_id"] for c in changes]).execute().data) or [] if changes else []
    except Exception as exc:
        logger.error("Change feed failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")

    by_id = {s["id"]: s for s in stores}
    for change in changes:
        change["store"] = by_id.get(change["store_id"])
    return {"items": changes}


# ── Signals ──────────────────────────────────────────────────────────────────

@router.get("/signals")
def list_signals(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Every signal with its texts and how many sellable stores it applies to."""
    signals = db_call("Signal list", lambda: (
        supabase.table("signals").select("*").order("group_name").order("name").execute().data)) or []
    counts = {r["slug"]: r for r in db_call("Signal counts", lambda: (
        supabase.rpc("signal_counts", {}).execute().data)) or []}
    return {
        "signals": [{**s, "stores": (counts.get(s["slug"]) or {}).get("stores", 0)} for s in signals],
        "total_stores": next((r["total"] for r in counts.values()), 0),
    }


@router.patch("/signals/{signal_id}")
def update_signal(
    signal_id: UUID,
    payload: SignalUpdate,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Edit texts or switch on/off. Orders already made are not affected."""
    try:
        return supabase.rpc("admin_update_signal", {
            "p_id": str(signal_id), "p_changes": payload.dict(exclude_none=True), "p_by": admin["id"],
        }).execute().data
    except Exception as exc:
        raise _refusal(exc, {
            "NOT_FOUND": (404, "Signal not found."),
            "TEXT_REQUIRED": (422, "Fill in the name, group, meaning, what to sell and limits before switching this on."),
            "LAST_SIGNAL": (409, "At least one signal must stay on."),
        })


# ── Orders ───────────────────────────────────────────────────────────────────

@router.get("/orders")
def list_orders(
    search: str = Query("", max_length=320),
    order_status: Optional[Literal["pending", "paid", "refunded", "expired"]] = Query(None, alias="status"),
    page: int = Query(1, ge=1, le=10000),
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """50 a page. Search covers the login and checkout email saved on the order.
    `revenue_usd` and `paid_orders` count paid orders only."""
    data = db_call("Order list", lambda: supabase.rpc("admin_list_orders", {
        "p_search": search.strip(), "p_status": order_status, "p_page": page, "p_size": PAGE_SIZE,
    }).execute().data)
    return {**data, "page": page, "page_size": PAGE_SIZE}


# ── Customers and admins ─────────────────────────────────────────────────────

@router.get("/users")
def list_users(
    search: str = Query("", max_length=320),
    page: int = Query(1, ge=1, le=10000),
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """50 a page, with the current login email. Totals count paid orders only."""
    data = db_call("Customer list", lambda: supabase.rpc("admin_list_customers", {
        "p_search": search.strip(), "p_page": page, "p_size": PAGE_SIZE,
    }).execute().data)
    return {**data, "page": page, "page_size": PAGE_SIZE}


@router.get("/admins")
def list_admins(admin: dict = Depends(get_current_admin), supabase: Client = Depends(get_supabase)):
    """Admins, and the last 50 changes to that list."""
    return db_call("Admin list", lambda: supabase.rpc("admin_list_admins", {}).execute().data)


@router.post("/admins", status_code=201)
def add_admin(
    payload: AdminAdd,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    try:
        return supabase.rpc("admin_add", {"p_email": payload.email, "p_by": admin["id"]}).execute().data
    except Exception as exc:
        raise _refusal(exc, {
            "NOT_ADMIN": (403, "Not enough privileges."),
            "NO_ACCOUNT": (404, "No account uses this email. They need to sign up first."),
            "EMAIL_NOT_CONFIRMED": (409, "This person has not confirmed their email yet."),
        })


@router.delete("/admins/{user_id}", status_code=204)
def remove_admin(
    user_id: UUID,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    try:
        supabase.rpc("admin_remove", {"p_user": str(user_id), "p_by": admin["id"]}).execute()
    except Exception as exc:
        raise _refusal(exc, {
            "NOT_ADMIN": (403, "Not enough privileges."),
            "NOT_FOUND": (404, "This person is not an admin."),
            "CANNOT_REMOVE_SELF": (409, "You cannot remove yourself."),
            "LAST_ADMIN": (409, "There must be at least one admin."),
        })
