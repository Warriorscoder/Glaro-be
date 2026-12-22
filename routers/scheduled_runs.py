"""Weekly scheduled scrape — run reports and "Run now".

The job itself runs on GitHub Actions in the scraper repo
(`.github/workflows/weekly-scrape.yml` → `weekly_run.py`) and writes one
`scheduled_runs` row per run with the service key. This router only reads those
rows and dispatches the workflow — it never runs the scraper. That is the point:
this backend is a Render free instance that sleeps after 15 idle minutes, has
no persistent disk, and cannot run Playwright.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import requests
from fastapi import APIRouter, Depends, HTTPException, Query, status
from supabase import Client

from config import Settings, get_settings
from dependencies import get_current_admin, get_supabase
from services.scraper_bridge import (
    MANUAL_CREDIT_RESERVE,
    WEEKLY_MONTHLY_CREDITS,
    WEEKLY_RUN_UTC_HOUR,
    WEEKLY_RUN_UTC_MINUTE,
    WEEKLY_RUN_WEEKDAY,
)

router = APIRouter(prefix="/api/admin", tags=["Admin — Scheduled runs"])
logger = logging.getLogger(__name__)

TABLE = "scheduled_runs"
SERPAPI_MONTHLY_LIMIT = 250
# A scheduled start can lag; only call it overdue well past the slot.
OVERDUE_GRACE = timedelta(hours=6)
# Must match ABANDONED_AFTER_HOURS in scraper/config.py: a `running` row older
# than this is a dead job, and must not block "Run now".
RUNNING_STALE_AFTER = timedelta(hours=8)

# Explicit columns: `report` is JSONB with domain lists and stays out of lists.
LIST_FIELDS = (
    "id,trigger,status,started_at,completed_at,credit_budget,credits_used,"
    "serpapi_left_after,refresh_targeted,refresh_ok,refresh_gated,refresh_failed,"
    "refresh_not_shopify,installs,uninstalls,discovery_domains,discovery_ok,"
    "discovery_gated,discovery_failed,sheet_rows,with_contact,db_failures,error,"
    "github_run_url"
)
SUMMARY_FIELDS = "id,trigger,status,started_at,completed_at,credits_used,refresh_ok,discovery_domains,installs,uninstalls,sheet_rows"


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


def latest_summary(supabase: Client) -> Optional[dict[str, Any]]:
    """Most recent run, for the Overview card. Never raises."""
    try:
        res = (supabase.table(TABLE).select(SUMMARY_FIELDS)
               .order("started_at", desc=True).limit(1).execute())
        return (res.data or [None])[0]
    except Exception as exc:
        logger.error("Latest scheduled run read failed: %s", exc)
        return None


@router.get("/scheduled-runs")
async def list_scheduled_runs(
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
        month = (supabase.table(TABLE).select("credits_used")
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

    latest_start = _parse_ts(runs[0]["started_at"]) if runs else None
    return {
        "items": runs,
        "month": {
            "weekly_credits_used": sum(int(r.get("credits_used") or 0) for r in month),
            "weekly_credits_budget": WEEKLY_MONTHLY_CREDITS,
            "manual_reserve": MANUAL_CREDIT_RESERVE,
            "serpapi_used": serpapi_used,
            "serpapi_limit": SERPAPI_MONTHLY_LIMIT,
            "serpapi_left": None if serpapi_used is None else SERPAPI_MONTHLY_LIMIT - serpapi_used,
        },
        "schedule": {
            **schedule_status(now, latest_start),
            "cron_utc": f"{WEEKLY_RUN_UTC_MINUTE} {WEEKLY_RUN_UTC_HOUR} * * {(WEEKLY_RUN_WEEKDAY + 1) % 7}",
        },
        "running": any(r.get("status") == "running" for r in runs),
    }


@router.get("/scheduled-runs/{run_id}")
async def get_scheduled_run(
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


@router.post("/scheduled-runs/dispatch", status_code=status.HTTP_202_ACCEPTED)
async def dispatch_scheduled_run(
    admin: dict = Depends(get_current_admin),
    supabase: Client = Depends(get_supabase),
    settings: Settings = Depends(get_settings),
):
    """Start the weekly workflow now. One short GitHub API call — a sleeping
    Render instance before or after does not matter.

    A dispatched run counts toward the month's 200 weekly credits, like any
    other run of the workflow.
    """
    if not settings.github_dispatch_token:
        raise HTTPException(status_code=503,
                            detail="GITHUB_DISPATCH_TOKEN is not configured on this server.")

    cutoff = (datetime.now(timezone.utc) - RUNNING_STALE_AFTER).isoformat()
    try:
        running = (supabase.table(TABLE).select("id").eq("status", "running")
                   .gte("started_at", cutoff).limit(1).execute().data) or []
    except Exception as exc:
        logger.error("Running-run check failed: %s", exc)
        raise HTTPException(status_code=500, detail="Database error.")
    if running:
        raise HTTPException(status_code=409, detail="A weekly run is already in progress.")

    url = (f"https://api.github.com/repos/{settings.github_scraper_repo}"
           f"/actions/workflows/{settings.github_workflow_file}/dispatches")
    try:
        resp = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {settings.github_dispatch_token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json={"ref": settings.github_workflow_ref, "inputs": {"trigger": "manual"}},
            timeout=15,
        )
    except requests.RequestException as exc:
        logger.error("GitHub dispatch failed: %s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Could not reach GitHub.")

    if resp.status_code != 204:
        # Never echo the token; GitHub's message is safe to surface.
        try:
            message = resp.json().get("message", "")
        except ValueError:
            message = ""
        logger.error("GitHub dispatch returned %s: %s", resp.status_code, message)
        raise HTTPException(status_code=502,
                            detail=f"GitHub refused the dispatch ({resp.status_code}): {message}")

    return {
        "message": "Weekly run dispatched. It appears in the list once the runner starts, "
                   "usually within a minute.",
        "dispatched_at": datetime.now(timezone.utc).isoformat(),
    }
