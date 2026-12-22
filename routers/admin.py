"""Admin API, rebuilt for the observation model.

What changed and why:

  * **Leads are gone.** A row is a store, once. The old model wrote one lead per
    matched signal, so a store with 15 signals became 15 rows and inflated the
    number the product was priced on.
  * **Manual QA is gone.** `lead.status` (valid/broken) had no successor: the
    pipeline now decides quality itself via fetch gating, computed confidence,
    and abstention when detection cannot see vendors. `/review/*` replaces it
    with the thing the pipeline *cannot* do for itself — adjudicating whether a
    detection was right. Those judgements persist as the precision corpus.
  * **Scraper flags all changed.** Every argument the old `/scraper/run` passed
    was removed in the v2 rebuild, and a bad flag fails into a log file rather
    than raising, so this returned 200 while nothing ran.
"""

import csv
import io
import logging
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse

from services.pricing import filters_from_sheet_key, price_sheet
from pydantic import BaseModel
from supabase import Client

from dependencies import get_current_admin, get_supabase
from models.requests import ScraperRunRequest, SheetQuery, SignalLabelRequest
from services import sheet_service
from services.scraper_bridge import (
    DETECTOR_VERSION,
    MIN_SIGNAL_SCORE,
    SIGNAL_SLUGS,
    SIGNAL_WEIGHTS,
    STORE_FRESHNESS_DAYS,
)

router = APIRouter(prefix="/api/admin", tags=["Admin"])
logger = logging.getLogger(__name__)

LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
os.makedirs(LOG_DIR, exist_ok=True)

SCRAPER_DIR = os.path.normpath(
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "..", "scraper")
)

# Sourced from the scraper's own config, not duplicated. The cadence is also
# the detection latency for an install/uninstall event.
STALE_DAYS = STORE_FRESHNESS_DAYS

# Only markets we sell. US discovery applies no structural market filter, so
# European and Canadian stores enter the catalog and can never become rows;
# without this they are re-crawled every cycle forever.
SELLABLE_COUNTRIES = ["USA", "Australia"]

# One refresh pass is ~20s/store at concurrency 3. Capped so a run cannot
# outlive the in-memory task handle it is tracked by.
REFRESH_BATCH_CAP = 400

active_tasks: dict[str, subprocess.Popen] = {}


class UserRoleUpdate(BaseModel):
    is_admin: bool


class SignalToggle(BaseModel):
    is_active: bool


class RescoreRequest(BaseModel):
    """Mirrors the `rescore.py` CLI. Re-runs detectors over stored fingerprints:
    no network, no SerpAPI spend, appends rather than deletes."""

    dry_run: bool = True
    only_stale_version: bool = True


def _scraper_python() -> str:
    """Prefer the scraper's own venv; fall back to whatever is running us."""
    candidate = os.path.join(SCRAPER_DIR, "venv", "Scripts", "python.exe")
    if os.path.exists(candidate):
        return candidate
    candidate = os.path.join(SCRAPER_DIR, "venv", "bin", "python")
    if os.path.exists(candidate):
        return candidate
    return sys.executable


# ── Overview ─────────────────────────────────────────────────────────────────

@router.get("/overview")
async def overview(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Pipeline health: coverage, freshness, spend, last run."""
    def count(table: str, **filters) -> int:
        try:
            q = supabase.table(table).select("id", count="exact").limit(0)
            for key, value in filters.items():
                q = q.eq(key, value)
            return q.execute().count or 0
        except Exception as exc:
            logger.error("Count failed for %s: %s", table, exc)
            return 0

    stale_cutoff = (datetime.now(timezone.utc) - timedelta(days=STALE_DAYS)).isoformat()
    try:
        stale = (supabase.table("stores").select("id", count="exact").limit(0)
                 .or_(f"last_checked_at.is.null,last_checked_at.lt.{stale_cutoff}")
                 .execute().count or 0)
    except Exception:
        stale = 0

    coverage: dict[str, dict[str, int]] = {"by_country": {}, "by_niche": {}, "by_maturity": {}}
    contactable = 0
    try:
        rows = (supabase.table("stores")
                .select("country,niche,maturity_tier,contact_email").execute().data) or []
        for row in rows:
            for field, bucket in (("country", "by_country"), ("niche", "by_niche"),
                                  ("maturity_tier", "by_maturity")):
                key = (row.get(field) or "Unknown") or "Unknown"
                coverage[bucket][key] = coverage[bucket].get(key, 0) + 1
            if row.get("contact_email"):
                contactable += 1
    except Exception as exc:
        logger.error("Coverage query failed: %s", exc)

    total_stores = count("stores")
    quota = await get_scraper_quota(admin, supabase)

    last_run = None
    try:
        res = (supabase.table("scraper_runs").select("*")
               .order("started_at", desc=True).limit(1).execute())
        last_run = (res.data or [None])[0]
    except Exception:
        pass

    # Imported here: routers.scheduled_runs is a sibling router, and the
    # Overview card is its only consumer in this module.
    from routers.scheduled_runs import latest_summary
    last_scheduled_run = latest_summary(supabase)

    return {
        "stores": total_stores,
        "observations": count("store_observations"),
        "changes": count("store_changes"),
        "sheets": count("sheets"),
        "sheet_rows": count("sheet_rows"),
        "stale_stores": stale,
        "contactable_stores": contactable,
        "contactable_pct": round(100 * contactable / total_stores, 1) if total_stores else 0,
        "coverage": coverage,
        "quota": quota,
        "last_run": last_run,
        "last_scheduled_run": last_scheduled_run,
        "detector_version": DETECTOR_VERSION,
    }


# ── Stores ───────────────────────────────────────────────────────────────────

STORE_LIST_FIELDS = (
    "id,domain,url,name,country,niche,status,maturity_tier,maturity_score,"
    "product_count,avg_price_usd,currency,contact_email,contact_source,last_checked_at"
)


@router.get("/stores")
async def list_stores(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
    country: Optional[str] = None,
    niche: Optional[str] = None,
    maturity: Optional[str] = None,
    status_filter: Optional[str] = Query(None, alias="status"),
    has_contact: Optional[bool] = None,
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
        if search:
            q = q.ilike("domain", f"%{search}%")
        res = q.order("last_checked_at", desc=True).range(start, start + page_size - 1).execute()
    except Exception as exc:
        logger.error("Store list failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error loading stores.")

    stores = res.data or []
    # Attach the latest signal set without dragging fingerprints along.
    signals_by_store: dict[str, list[str]] = {}
    if stores:
        try:
            obs = (supabase.table("store_observations")
                   .select("store_id,signals,observed_at")
                   .in_("store_id", [s["id"] for s in stores])
                   .order("observed_at", desc=True).execute().data) or []
            for row in obs:
                signals_by_store.setdefault(row["store_id"], row.get("signals") or [])
        except Exception as exc:
            logger.error("Signal attach failed: %s", exc)

    for store in stores:
        store["signals"] = signals_by_store.get(store["id"], [])

    return {"items": stores, "total": res.count or 0, "page": page, "page_size": page_size}


@router.get("/stores/{store_id}")
async def store_detail(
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
async def store_fingerprint(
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

@router.get("/review/queue")
async def review_queue(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
    limit: int = 25,
):
    """Stores most worth adjudicating.

    Prioritised by what the measurement actually needs: stores where detection
    abstained (vendor scripts unattributable), then low-confidence signals, then
    anything not yet labelled.
    """
    try:
        obs = (supabase.table("store_observations")
               .select("store_id,observed_at,signals,signal_detail,attributes,fetch_quality")
               .order("observed_at", desc=True).limit(400).execute().data) or []
        labelled = {row["store_id"] for row in
                    ((supabase.table("signal_labels").select("store_id").execute().data) or [])}
    except Exception as exc:
        logger.error("Review queue failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")

    latest: dict[str, dict] = {}
    for row in obs:
        latest.setdefault(row["store_id"], row)

    candidates = []
    for store_id, row in latest.items():
        if store_id in labelled:
            continue
        attributes = row.get("attributes") or {}
        detail = row.get("signal_detail") or {}
        confidences = [v.get("confidence", 1) for v in detail.values() if isinstance(v, dict)]
        min_conf = min(confidences) if confidences else 1.0

        if attributes.get("first_party_proxy_suspected"):
            reason, priority = "detection abstained (vendor scripts unattributable)", 0
        elif min_conf < 0.85:
            reason, priority = f"low confidence ({min_conf:.2f})", 1
        elif not detail:
            reason, priority = "no signals detected", 2
        else:
            reason, priority = "unlabelled", 3

        candidates.append({
            "store_id": store_id,
            "priority": priority,
            "reason": reason,
            "min_confidence": round(min_conf, 3),
            "signals": row.get("signals") or [],
            "observed_at": row.get("observed_at"),
        })

    candidates.sort(key=lambda c: (c["priority"], c["min_confidence"]))
    candidates = candidates[:limit]

    if candidates:
        try:
            stores = (supabase.table("stores")
                      .select("id,domain,url,name,country,niche,maturity_tier")
                      .in_("id", [c["store_id"] for c in candidates]).execute().data) or []
            by_id = {s["id"]: s for s in stores}
            for c in candidates:
                c["store"] = by_id.get(c["store_id"])
        except Exception as exc:
            logger.error("Review store attach failed: %s", exc)

    return {"items": candidates, "unlabelled_total": len(latest) - len(labelled)}


@router.post("/review/{store_id}")
async def submit_label(
    store_id: str,
    payload: SignalLabelRequest,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Record a judgement. Re-labelling the same signal overwrites."""
    if payload.verdict not in ("correct", "incorrect", "unclear"):
        raise HTTPException(status_code=400, detail="verdict must be correct, incorrect or unclear.")
    if SIGNAL_SLUGS and payload.signal_slug not in SIGNAL_SLUGS:
        raise HTTPException(status_code=400, detail=f"unknown signal {payload.signal_slug!r}")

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
async def review_accuracy(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Per-signal precision from human labels.

    Precision is the number that matters, not recall: missing a store costs
    nothing, but a wrong claim is a wasted email and — because evidence ships
    with every row — a visible error the buyer can catch.
    """
    try:
        labels = (supabase.table("signal_labels")
                  .select("signal_slug,verdict").execute().data) or []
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
    for slug in (SIGNAL_SLUGS or sorted(tally)):
        counts = tally.get(slug, {"correct": 0, "incorrect": 0, "unclear": 0})
        decided = counts["correct"] + counts["incorrect"]
        out.append({
            "slug": slug,
            "weight": SIGNAL_WEIGHTS.get(slug),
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

@router.post("/sheets/build")
async def build_sheet(
    query: SheetQuery,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Assemble a sheet from stores already held. No scraping, no API spend."""
    rows = sheet_service.build_rows(supabase, query)
    sheet = sheet_service.get_or_create_sheet(supabase, query, len(rows)) if query.persist else None

    if sheet and rows:
        try:
            supabase.table("sheet_rows").upsert([{
                "sheet_id": sheet["id"],
                "store_id": r["store_id"],
                "signals": r["signals"],
                "evidence": r["evidence"],
                "angle": r["angle"],
            } for r in rows], on_conflict="sheet_id,store_id").execute()
        except Exception as exc:
            logger.error("Sheet row persist failed: %s", exc)

    distinct_angles = len({r["angle"] for r in rows if r["angle"]})
    return {
        "sheet_id": (sheet or {}).get("id"),
        "total": len(rows),
        "items": rows[:100],
        # The opener is the product; repeats make a sheet read mail-merged.
        "distinct_angles": distinct_angles,
        "min_score": query.min_score if query.min_score is not None else MIN_SIGNAL_SCORE,
    }


@router.get("/sheets")
async def list_sheets(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    try:
        res = (supabase.table("sheets").select("*")
               .order("last_built_at", desc=True).execute())
    except Exception as exc:
        logger.error("Sheet list failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")
    # Sheets carry no stored price; show what checkout would charge today.
    return [
        {**s, "price_usd": price_sheet(s.get("total_rows") or 0,
                                       *filters_from_sheet_key(s.get("query_hash")))}
        for s in res.data or []
    ]


@router.get("/sheets/{sheet_id}/rows")
async def sheet_rows(
    sheet_id: str,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    try:
        rows = (supabase.table("sheet_rows")
                .select("store_id,signals,evidence,angle,created_at")
                .eq("sheet_id", sheet_id).execute().data) or []
        if not rows:
            return {"items": []}
        stores = (supabase.table("stores").select(STORE_LIST_FIELDS)
                  .in_("id", [r["store_id"] for r in rows]).execute().data) or []
    except Exception as exc:
        logger.error("Sheet rows failed for %s: %s", sheet_id, exc)
        raise HTTPException(status_code=500, detail="Database error.")

    by_id = {s["id"]: s for s in stores}
    return {"items": [{**(by_id.get(r["store_id"]) or {}), **r} for r in rows]}


@router.get("/sheets/{sheet_id}/export.csv")
async def export_sheet(
    sheet_id: str,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Admin-side export, no purchase required."""
    from services.download_service import CSV_COLUMNS, STORE_FIELDS, _flatten_evidence

    try:
        rows = (supabase.table("sheet_rows").select("store_id,signals,evidence,angle")
                .eq("sheet_id", sheet_id).execute().data) or []
        stores = (supabase.table("stores").select(STORE_FIELDS)
                  .in_("id", [r["store_id"] for r in rows]).execute().data) or [] if rows else []
    except Exception as exc:
        logger.error("Sheet export failed for %s: %s", sheet_id, exc)
        raise HTTPException(status_code=500, detail="Database error.")

    by_id = {s["id"]: s for s in stores}
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(CSV_COLUMNS)
    for row in rows:
        store = by_id.get(row["store_id"]) or {}
        signals = row.get("signals") or []
        writer.writerow([
            store.get("name") or store.get("domain") or "", store.get("url") or "",
            store.get("country") or "", store.get("niche") or "",
            store.get("maturity_tier") or "",
            store.get("product_count") if store.get("product_count") is not None else "",
            store.get("avg_price_usd") if store.get("avg_price_usd") is not None else "",
            store.get("currency") or "", store.get("contact_email") or "",
            store.get("contact_source") or "", " | ".join(signals), len(signals),
            row.get("angle") or "", _flatten_evidence(row.get("evidence")),
            store.get("last_checked_at") or "",
        ])
    stream.seek(0)
    return StreamingResponse(
        iter([stream.getvalue()]), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="sheet-{sheet_id[:8]}.csv"'},
    )


# ── Changes ──────────────────────────────────────────────────────────────────

@router.get("/changes")
async def list_changes(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
    change_type: Optional[str] = None,
    vendor: Optional[str] = None,
    limit: int = 100,
):
    """Install/uninstall feed. An uninstall is a timed buying trigger."""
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
async def list_signals(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """The 8 base signals, with how often each fires across the population.

    Frequency is the number that matters: a signal present on most of the market
    describes the market, not the store.
    """
    try:
        signals = supabase.table("signals").select("*").order("slug").execute().data or []
        obs = (supabase.table("store_observations")
               .select("store_id,signals,observed_at")
               .order("observed_at", desc=True).execute().data) or []
    except Exception as exc:
        logger.error("Signal list failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")

    latest: dict[str, list[str]] = {}
    for row in obs:
        latest.setdefault(row["store_id"], row.get("signals") or [])

    population = len(latest)
    frequency: dict[str, int] = {}
    for slugs in latest.values():
        for slug in slugs:
            frequency[slug] = frequency.get(slug, 0) + 1

    for signal in signals:
        count = frequency.get(signal["slug"], 0)
        signal["fires_on"] = count
        signal["fires_pct"] = round(100 * count / population, 1) if population else 0
        signal["weight"] = SIGNAL_WEIGHTS.get(signal["slug"])

    return {"signals": signals, "population": population, "min_score": MIN_SIGNAL_SCORE}


@router.patch("/signals/{signal_id}")
async def toggle_signal(
    signal_id: str,
    payload: SignalToggle,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    try:
        res = (supabase.table("signals").update({"is_active": payload.is_active})
               .eq("id", signal_id).execute())
    except Exception as exc:
        logger.error("Signal toggle failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")
    if not res.data:
        raise HTTPException(status_code=404, detail="Signal not found.")
    return res.data[0]


# ── Scraper control ──────────────────────────────────────────────────────────

@router.get("/scraper/quota")
async def get_scraper_quota(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """SerpAPI spend for the current month, from the ledger the scraper writes."""
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    try:
        res = (supabase.table("api_quota").select("used")
               .eq("service", "serpapi").eq("month", month).execute())
        used = (res.data or [{}])[0].get("used", 0) if res.data else 0
    except Exception as exc:
        logger.error("Quota read failed: %s", exc)
        used = 0
    return {"limit": 250, "consumed": used, "month": month}


@router.post("/scraper/run")
async def run_scraper(
    req: ScraperRunRequest,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Start a scrape and return a task id to poll for logs.

    Every flag here changed in the v2 rebuild — `--signal`/`--all-signals` are
    gone in favour of `--signals`, and qualification flags were added. A wrong
    argument exits into the log file rather than raising, so this used to return
    200 while nothing ran.
    """
    task_id = str(uuid.uuid4())
    log_path = os.path.join(LOG_DIR, f"{task_id}.log")
    script = os.path.join(SCRAPER_DIR, "scraper.py")

    cmd = [_scraper_python(), script, "--limit", str(req.limit),
           "--concurrency", str(req.concurrency)]

    if req.urls_file:
        cmd += ["--urls-file", req.urls_file]
    if req.niche:
        cmd += ["--niche", req.niche]
    if req.country:
        cmd += ["--country", req.country]
    elif not req.urls_file:
        raise HTTPException(status_code=400, detail="country is required unless urls_file is given.")

    cmd += ["--signals", ",".join(req.signals) if req.signals else "all"]
    if req.min_score is not None:
        cmd += ["--min-score", str(req.min_score)]
    if req.min_maturity:
        cmd += ["--min-maturity", req.min_maturity]
    if req.require_contact:
        cmd.append("--require-contact")
    if req.dry_run:
        cmd.append("--dry-run")

    try:
        with open(log_path, "w", encoding="utf-8") as log_file:
            process = subprocess.Popen(cmd, stdout=log_file, stderr=subprocess.STDOUT,
                                       cwd=SCRAPER_DIR)
        active_tasks[task_id] = process
    except Exception as exc:
        logger.error("Scraper start failed: %s", exc)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail=f"Failed to start scraper: {exc}")

    try:
        supabase.table("scraper_runs").insert({
            "task_id": task_id,
            "niche": req.niche or "all",
            "country": req.country or "all",
            "limit_count": req.limit,
            "status": "running",
            "started_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
    except Exception as exc:
        logger.error("scraper_runs insert failed: %s", exc)

    return {"message": "Scraper started.", "task_id": task_id, "command": " ".join(cmd[1:])}


# Matches the v2 progress line:
#   [PROGRESS] discovered=40 scraped=34 skipped=0 failed=6 quality_gated=0
#   signals=132 sheet_rows=18 contacts=7 db_failures=8
_PROGRESS_RE = re.compile(
    r"\[PROGRESS\]\s+discovered=(\d+)\s+scraped=(\d+)\s+skipped=(\d+)\s+failed=(\d+)"
    r"\s+quality_gated=(\d+)\s+signals=(\d+)\s+sheet_rows=(\d+)\s+contacts=(\d+)"
    r"\s+db_failures=(\d+)"
)
_PROGRESS_FIELDS = ("discovered", "scraped", "skipped", "failed", "quality_gated",
                    "signals", "sheet_rows", "contacts", "db_failures")


@router.get("/scraper/logs/{task_id}")
async def get_scraper_logs(
    task_id: str,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
    offset: int = 0,
):
    log_path = os.path.join(LOG_DIR, f"{task_id}.log")
    if not os.path.exists(log_path):
        raise HTTPException(status_code=404, detail="No logs for this task.")

    with open(log_path, "r", encoding="utf-8", errors="replace") as handle:
        lines = handle.readlines()

    progress = {field: 0 for field in _PROGRESS_FIELDS}
    for line in reversed(lines):
        match = _PROGRESS_RE.search(line)
        if match:
            progress = {f: int(v) for f, v in zip(_PROGRESS_FIELDS, match.groups())}
            break

    process = active_tasks.get(task_id)
    running = process is not None and process.poll() is None
    if process is not None and not running:
        exit_code = process.returncode
        active_tasks.pop(task_id, None)
        try:
            supabase.table("scraper_runs").update({
                "status": "completed" if exit_code == 0 else "failed",
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "discovered_urls": progress["discovered"],
                "scraped_stores": progress["scraped"],
                "skipped_stores": progress["skipped"],
                "failed_stores": progress["failed"],
                "signals_count": progress["signals"],
                "leads_count": progress["sheet_rows"],
                "db_failures": progress["db_failures"],
            }).eq("task_id", task_id).execute()
        except Exception as exc:
            logger.error("scraper_runs update failed: %s", exc)

    return {
        "task_id": task_id,
        "running": running,
        "progress": progress,
        "lines": [line.rstrip("\n") for line in lines[offset:]],
        "next_offset": len(lines),
    }


@router.post("/scraper/abort/{task_id}")
async def abort_scraper(
    task_id: str,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    process = active_tasks.get(task_id)
    if process is None or process.poll() is not None:
        raise HTTPException(status_code=404, detail="No running task with that id.")
    process.terminate()
    active_tasks.pop(task_id, None)
    try:
        supabase.table("scraper_runs").update({
            "status": "aborted",
            "completed_at": datetime.now(timezone.utc).isoformat(),
        }).eq("task_id", task_id).execute()
    except Exception as exc:
        logger.error("Abort update failed: %s", exc)
    return {"message": "Aborted.", "task_id": task_id}


@router.get("/scraper/history")
async def scraper_history(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
    limit: int = 25,
):
    try:
        res = (supabase.table("scraper_runs").select("*")
               .order("started_at", desc=True).limit(limit).execute())
        return res.data or []
    except Exception as exc:
        logger.error("Scraper history failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")


@router.get("/scraper/detector-status")
async def detector_status(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """How many stores were last scored by an older detector.

    This is the number that says whether a rescore is worth running. Only the
    *latest* observation per store counts — `store_observations` is append-only,
    so older rows are expected to carry older versions and are not stale.
    """
    try:
        obs = (supabase.table("store_observations")
               .select("store_id,detector_version,observed_at")
               .order("observed_at", desc=True).execute().data) or []
    except Exception as exc:
        logger.error("Detector status failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")

    latest: dict[str, Optional[str]] = {}
    for row in obs:
        latest.setdefault(row["store_id"], row.get("detector_version"))

    stale = sum(1 for version in latest.values() if version != DETECTOR_VERSION)
    return {
        "detector_version": DETECTOR_VERSION,
        "scored_stores": len(latest),
        "stale_version_stores": stale,
    }


@router.post("/scraper/rescore")
async def run_rescore(
    req: RescoreRequest,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Re-run detectors over stored fingerprints. **Costs zero SerpAPI credits.**

    `rescore.py` requires exactly one of `--dry-run` / `--apply`; passing neither
    exits into the log file rather than raising.
    """
    task_id = str(uuid.uuid4())
    log_path = os.path.join(LOG_DIR, f"{task_id}.log")

    cmd = [_scraper_python(), os.path.join(SCRAPER_DIR, "rescore.py"),
           "--dry-run" if req.dry_run else "--apply"]
    if req.only_stale_version:
        cmd.append("--only-stale-version")

    try:
        with open(log_path, "w", encoding="utf-8") as log_file:
            active_tasks[task_id] = subprocess.Popen(
                cmd, stdout=log_file, stderr=subprocess.STDOUT, cwd=SCRAPER_DIR)
    except Exception as exc:
        logger.error("Rescore start failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"Failed to start rescore: {exc}")

    return {
        "task_id": task_id,
        "dry_run": req.dry_run,
        "serpapi_credits": 0,
        "message": "Re-scoring stored fingerprints."
                   + ("" if req.dry_run else " Observations will be appended."),
    }


# ── Orders ───────────────────────────────────────────────────────────────────

@router.get("/orders")
async def list_orders(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    try:
        res = (supabase.table("purchases")
               .select("id,user_id,sheet_id,payment_id,payment_method,status,amount_usd,created_at,"
                       "sheets(niche,country,signal_slugs,total_rows)")
               .order("created_at", desc=True).execute())
    except Exception as exc:
        logger.error("Orders query failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")

    orders, revenue_usd = [], 0.0
    for row in res.data or []:
        sheet = row.get("sheets") or {}
        if row.get("status") == "completed":
            revenue_usd += float(row.get("amount_usd") or 0)
        # amount_usd stays top-level: the Orders and Users pages read it there.
        orders.append({**row, "sheet": sheet})

    return {
        "items": orders,
        "revenue_usd": round(revenue_usd, 2),
    }


# ── Users ────────────────────────────────────────────────────────────────────

@router.get("/users")
async def list_users(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    try:
        profiles = supabase.table("profiles").select("*").execute().data or []
        admin_ids = {row["user_id"] for row in
                     ((supabase.table("admins").select("user_id").execute().data) or [])}
    except Exception as exc:
        logger.error("User list failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")

    for profile in profiles:
        profile["is_admin"] = profile.get("id") in admin_ids or profile.get("user_id") in admin_ids
    return profiles


@router.patch("/users/{user_id}/role")
async def update_user_role(
    user_id: str,
    payload: UserRoleUpdate,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    try:
        if payload.is_admin:
            supabase.table("admins").upsert({"user_id": user_id}, on_conflict="user_id").execute()
        else:
            supabase.table("admins").delete().eq("user_id", user_id).execute()
    except Exception as exc:
        logger.error("Role update failed for %s: %s", user_id, exc)
        raise HTTPException(status_code=500, detail="Database error.")
    return {"user_id": user_id, "is_admin": payload.is_admin}


# ── Refresh ──────────────────────────────────────────────────────────────────
# Two steps on purpose: preview what is stale, then run against that exact list.
# Re-querying at launch would let the set drift between what an admin reviewed
# and what actually ran.


class RefreshRunRequest(BaseModel):
    store_ids: list[str]
    concurrency: int = 3


@router.get("/refresh/preview")
async def refresh_preview(
    threshold_days: Optional[int] = Query(None, ge=1, le=365),
    limit: int = Query(REFRESH_BATCH_CAP, ge=1, le=2000),
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Stores due a re-crawl. Pure query — **costs zero SerpAPI credits**.

    Refresh is the only thing that produces a second observation of a store,
    which is what change detection needs to emit an install or uninstall event.
    """
    days = threshold_days if threshold_days is not None else STALE_DAYS
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    try:
        res = (supabase.table("stores")
               .select("id,domain,url,country,niche,maturity_tier,last_checked_at,contact_email")
               .or_(f"last_checked_at.is.null,last_checked_at.lt.{cutoff.isoformat()}")
               .not_.in_("status", ["dead", "not_shopify"])
               .in_("country", SELLABLE_COUNTRIES)
               .order("last_checked_at", desc=False)
               .limit(limit).execute())
    except Exception as exc:
        logger.error("Refresh preview failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"Could not load stale stores: {exc}")

    items = []
    now = datetime.now(timezone.utc)
    for row in res.data or []:
        checked = row.get("last_checked_at")
        age = None
        if checked:
            try:
                age = (now - datetime.fromisoformat(checked.replace("Z", "+00:00"))).days
            except ValueError:
                age = None
        items.append({**row, "days_stale": age})

    return {
        "threshold_days": days,
        "total": len(items),
        "batch_cap": REFRESH_BATCH_CAP,
        # ~20s per store at concurrency 3: homepage, products.json, sitemap, subpages.
        "estimated_minutes": round(len(items) * 20 / 60 / 3, 1),
        "serpapi_credits": 0,
        "items": items,
    }


@router.post("/refresh/run")
async def refresh_run(
    req: RefreshRunRequest,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Re-crawl an explicit set of stores. No discovery, so no credits."""
    if not req.store_ids:
        raise HTTPException(status_code=400, detail="store_ids is required.")
    if len(req.store_ids) > REFRESH_BATCH_CAP:
        raise HTTPException(
            status_code=400,
            detail=f"{len(req.store_ids)} stores exceeds the batch cap of "
                   f"{REFRESH_BATCH_CAP}. Refresh in batches — ordering by "
                   f"last_checked_at means the next run resumes where this one stops.",
        )

    try:
        res = (supabase.table("stores").select("url")
               .in_("id", req.store_ids).execute())
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not resolve stores: {exc}")

    urls = [r["url"] for r in (res.data or []) if r.get("url")]
    if not urls:
        raise HTTPException(status_code=404, detail="None of those store ids resolved to a URL.")

    task_id = str(uuid.uuid4())
    urls_path = os.path.join(LOG_DIR, f"{task_id}.urls.txt")
    log_path = os.path.join(LOG_DIR, f"{task_id}.log")
    with open(urls_path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(urls))

    cmd = [_scraper_python(), os.path.join(SCRAPER_DIR, "scraper.py"),
           "--urls-file", urls_path,
           "--limit", str(len(urls)),
           "--concurrency", str(req.concurrency)]
    try:
        with open(log_path, "w", encoding="utf-8") as log_file:
            active_tasks[task_id] = subprocess.Popen(
                cmd, stdout=log_file, stderr=subprocess.STDOUT, cwd=SCRAPER_DIR)
    except Exception as exc:
        logger.error("Refresh start failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"Failed to start refresh: {exc}")

    return {"task_id": task_id, "stores": len(urls), "serpapi_credits": 0,
            "message": f"Refreshing {len(urls)} stores."}
