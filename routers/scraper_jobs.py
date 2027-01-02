"""Scraper jobs. They run on GitHub Actions in the scraper repo, never here: this
server sleeps when idle and has no browser. A job is a `scheduled_runs` row: we
queue it, GitHub runs it and writes progress and the report to the same row.
"""


import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Optional

import requests
from fastapi import APIRouter, Depends, HTTPException, Query, status
from supabase import Client

from config import Settings, get_settings
from dependencies import get_current_admin, get_supabase
from models.requests import JobRequest
from services.constants import (
    MANUAL_MONTHLY_CREDITS,
    SEARCH_CREDITS,
    WEEKLY_MONTHLY_CREDITS,
    WEEKLY_RUN_UTC_HOUR,
    WEEKLY_RUN_UTC_MINUTE,
    WEEKLY_RUN_WEEKDAY,
)

router = APIRouter(prefix="/api/admin", tags=["Admin — Scraper jobs"])
logger = logging.getLogger(__name__)

TABLE = "scheduled_runs"
# A scheduled start can lag; only call it overdue well past the slot.
OVERDUE_GRACE = timedelta(hours=6)
# Explicit columns: `report` is JSONB with domain lists and stays out of lists.
LIST_FIELDS = (
    "id,trigger,status,started_at,completed_at,credit_budget,credits_used,"
    "serpapi_left_after,refresh_targeted,refresh_ok,refresh_gated,refresh_failed,"
    "refresh_not_shopify,installs,uninstalls,discovery_domains,discovery_ok,"
    "discovery_gated,discovery_failed,sheet_rows,with_contact,db_failures,error,"
    "github_run_url,job,params,progress,checks_status"
)

def _slot(now: datetime, weeks_back: int = 0) -> datetime:
    """The most recent scheduled slot at or before `now`, minus N weeks."""
    days = (now.weekday() - WEEKLY_RUN_WEEKDAY) % 7
    slot = (now - timedelta(days=days)).replace(
        hour=WEEKLY_RUN_UTC_HOUR, minute=WEEKLY_RUN_UTC_MINUTE, second=0, microsecond=0)
    if slot > now:
        slot -= timedelta(days=7)
    return slot - timedelta(weeks=weeks_back)


def schedule_status(now: datetime, latest_start: Optional[datetime]) -> dict[str, Any]:
    previous = _slot(now)
    next_run = previous + timedelta(days=7)
    never_run = latest_start is None
    # Overdue: we are well past the last slot and nothing has started since.
    overdue = (not never_run and now - previous > OVERDUE_GRACE
               and latest_start < previous - timedelta(hours=1))
    return {
        "next_run_at": next_run.isoformat(),
        "previous_slot_at": previous.isoformat(),
        "never_run": never_run,
        "overdue": overdue,
    }


def _parse_ts(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


@router.get("/scheduled-runs")
def list_scheduled_runs(
    limit: int = Query(25, ge=1, le=200),
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Run history plus the month's budget and schedule state."""
    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    try:
        runs = (supabase.table(TABLE).select(LIST_FIELDS)
                .order("started_at", desc=True).limit(limit).execute().data) or []
        month = (supabase.table(TABLE).select("credits_used,job")
                 .gte("started_at", month_start.isoformat()).execute().data) or []
    except Exception as exc:
        logger.error("Scheduled runs query failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")

    try:
        quota = (supabase.table("api_quota").select("used")
                 .eq("service", "serpapi").eq("month", now.strftime("%Y-%m")).execute().data) or []
        serpapi_used = int(quota[0].get("used") or 0) if quota else 0
    except Exception as exc:
        logger.error("Quota read failed: %s", exc)
        serpapi_used = None

    weekly = [r for r in runs if r.get("job") == "weekly"]
    latest_start = _parse_ts(weekly[0]["started_at"]) if weekly else None
    return {
        "items": runs,
        "month": {
            "weekly_credits_used": sum(int(r.get("credits_used") or 0) for r in month if r.get("job") == "weekly"),
            "manual_credits_used": sum(int(r.get("credits_used") or 0) for r in month if r.get("job") == "discover"),
            "weekly_credits_budget": WEEKLY_MONTHLY_CREDITS,
            "manual_credits_budget": MANUAL_MONTHLY_CREDITS,
            "serpapi_used": serpapi_used,
            "serpapi_limit": SEARCH_CREDITS,
            "serpapi_left": None if serpapi_used is None else SEARCH_CREDITS - serpapi_used,
        },
        "schedule": {
            **schedule_status(now, latest_start),
            "cron_utc": f"{WEEKLY_RUN_UTC_MINUTE} {WEEKLY_RUN_UTC_HOUR} * * {(WEEKLY_RUN_WEEKDAY + 1) % 7}",
        },
        "running": any(r.get("status") in ("queued", "running") for r in runs),
    }


@router.get("/scheduled-runs/{run_id}")
def get_scheduled_run(
    run_id: str,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    try:
        uuid.UUID(run_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Run not found.")
    try:
        res = supabase.table(TABLE).select("*").eq("id", run_id).limit(1).execute()
    except Exception as exc:
        logger.error("Scheduled run read failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")
    if not res.data:
        raise HTTPException(status_code=404, detail="Run not found.")
    return res.data[0]


def _github(settings: Settings, path: str, payload: Optional[dict] = None) -> None:
    if not settings.github_dispatch_token:
        raise HTTPException(status_code=503, detail="GitHub access is not set up on this server (GITHUB_DISPATCH_TOKEN).")
    try:
        resp = requests.post(
            f"https://api.github.com/repos/{settings.github_scraper_repo}/actions/{path}",
            headers={"Authorization": f"Bearer {settings.github_dispatch_token}",
                     "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
            json=payload, timeout=15)
    except requests.RequestException as exc:
        logger.error("GitHub call failed: %s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Could not reach GitHub.")
    if resp.status_code not in (202, 204):
        logger.error("GitHub returned %s: %s", resp.status_code, resp.text[:300])
        raise HTTPException(status_code=502, detail=f"GitHub refused the request ({resp.status_code}).")


def _close(supabase: Client, job_id: str, job_status: str, error: Optional[str]) -> None:
    supabase.table(TABLE).update({
        "status": job_status, "error": error, "completed_at": datetime.now(timezone.utc).isoformat(),
    }).eq("id", job_id).eq("status", "queued").execute()


@router.post("/scraper/jobs", status_code=status.HTTP_202_ACCEPTED)
def start_job(
    req: JobRequest,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
    settings: Settings = Depends(get_settings),
):
    if not settings.github_dispatch_token:
        raise HTTPException(status_code=503, detail="GitHub access is not set up on this server (GITHUB_DISPATCH_TOKEN).")
    params = {"discover": {"niche": req.niche, "country": req.country, "credits": req.credits},
              "refresh": {"limit": req.limit}}.get(req.job, {})
    try:
        job_id = supabase.rpc("queue_scraper_job", {
            "p_job": req.job, "p_params": params, "p_by": admin["id"],
            "p_manual_credits": MANUAL_MONTHLY_CREDITS}).execute().data
    except Exception as exc:
        if "JOB_RUNNING" in str(exc):
            raise HTTPException(status_code=409, detail="Another scraper job is waiting or running. Only one can run at a time.")
        if "NO_CREDITS" in str(exc):
            raise HTTPException(status_code=409, detail=f"Manual searches may use {MANUAL_MONTHLY_CREDITS} credits a month. Choose fewer, or wait for next month.")
        logger.error("Could not queue job: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")
    try:
        _github(settings, f"workflows/{settings.github_workflow_file}/dispatches",
                {"ref": settings.github_workflow_ref, "inputs": {"trigger": "manual", "job_id": job_id}})
    except HTTPException as exc:
        _close(supabase, job_id, "failed", str(exc.detail))
        raise
    return {"id": job_id, "status": "queued"}


def _job(supabase: Client, job_id: uuid.UUID, columns: str) -> dict:
    try:
        rows = supabase.table(TABLE).select(columns).eq("id", str(job_id)).execute().data
    except Exception as exc:
        logger.error("Job read failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")
    if not rows:
        raise HTTPException(status_code=404, detail="Run not found.")
    return rows[0]


@router.post("/scraper/jobs/{job_id}/stop", status_code=status.HTTP_202_ACCEPTED)
def stop_job(
    job_id: uuid.UUID,
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
    settings: Settings = Depends(get_settings),
):
    """A waiting job is closed at once. A running one is cancelled on GitHub,
    whose last step records the ending."""
    _job(supabase, job_id, "id")
    _close(supabase, str(job_id), "cancelled", "Stopped by admin before it started.")
    job = _job(supabase, job_id, "status,github_run_id")
    if job["status"] == "running":
        if not job.get("github_run_id"):
            raise HTTPException(status_code=409, detail="This run was not started on GitHub, so it cannot be stopped here.")
        _github(settings, f"runs/{job['github_run_id']}/cancel")
        return {"status": "stopping"}
    return {"status": job["status"]}


@router.post("/scheduled-runs/{job_id}/publish")
def publish_held(
    job_id: uuid.UUID,
    phase: Literal["refresh", "discovery"] = Query(...),
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
):
    """Make results live that the automatic checks held back."""
    report = _job(supabase, job_id, "report").get("report") or {}
    entry = (report.get("published") or {}).get(phase) or {}
    if not entry.get("held") or not entry.get("run_id"):
        raise HTTPException(status_code=409, detail="Nothing is being held back here.")
    try:
        stores = supabase.rpc("promote_store_results", {"p_run": entry["run_id"]}).execute().data or 0
        entry.update(held=False, stores=stores, released_by=admin.get("email"))
        supabase.table(TABLE).update({"report": report}).eq("id", str(job_id)).execute()
    except Exception as exc:
        logger.error("Publish failed for %s/%s: %s", job_id, phase, exc)
        raise HTTPException(status_code=500, detail="Database error.")
    return {"stores": stores}
