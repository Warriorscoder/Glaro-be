"""Single import point for logic shared with the scraper.

Scoring rules must not drift between the process that writes sheets and the API
that rebuilds them, so `signal_score` and `build_angle` are imported from the
scraper rather than reimplemented here.

**Why this is more than `sys.path.insert`:** both packages contain a top-level
module named `config`. `backend/config.py` is already in `sys.modules` by the
time this runs, so a plain `from config import ...` silently returns the
*backend's* settings module — and `scraper/outreach.py` does the same import
internally, so it would break the same way. The loader below swaps the affected
names out of `sys.modules` for the duration of the import and restores them
afterwards, so neither package sees the other's modules.

The coupling has one consequence worth knowing: the backend cannot run without
the sibling `scraper/` directory present. Everything imported is pure — no
network, no database, no Playwright — so it costs nothing at request time.
"""

import logging
import os
import sys

logger = logging.getLogger(__name__)

SCRAPER_DIR = os.path.normpath(
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "..", "scraper")
)

# Top-level module names the scraper owns that could collide with the backend's.
_SHADOWED = ("config", "outreach", "export", "vendors", "detectors",
             "signals", "fingerprint", "maturity", "contacts")


def _load_from_scraper() -> dict:
    """Import the scraper's pure modules without letting names collide."""
    saved = {name: sys.modules.pop(name) for name in _SHADOWED if name in sys.modules}
    sys.path.insert(0, SCRAPER_DIR)
    try:
        import config as scraper_config
        import export as scraper_export
        import outreach as scraper_outreach

        return {
            "COUNTRIES": list(scraper_config.COUNTRIES),
            "STORE_FRESHNESS_DAYS": scraper_config.STORE_FRESHNESS_DAYS,
            "NICHES": list(scraper_config.NICHES),
            "SIGNAL_SLUGS": list(scraper_config.SIGNAL_SLUGS),
            "SIGNAL_WEIGHTS": dict(scraper_config.SIGNAL_WEIGHTS),
            "MIN_SIGNAL_SCORE": scraper_config.MIN_SIGNAL_SCORE,
            "MIN_BLOG_ARTICLES": scraper_config.MIN_BLOG_ARTICLES,
            "DETECTOR_VERSION": scraper_config.DETECTOR_VERSION,
            "WEEKLY_RUN_WEEKDAY": scraper_config.WEEKLY_RUN_WEEKDAY,
            "WEEKLY_RUN_UTC_HOUR": scraper_config.WEEKLY_RUN_UTC_HOUR,
            "WEEKLY_RUN_UTC_MINUTE": scraper_config.WEEKLY_RUN_UTC_MINUTE,
            "WEEKLY_MONTHLY_CREDITS": scraper_config.WEEKLY_MONTHLY_CREDITS,
            "MANUAL_CREDIT_RESERVE": scraper_config.MANUAL_CREDIT_RESERVE,
            "ANGLE_PRIORITY": list(scraper_outreach.ANGLE_PRIORITY),
            "SHEET_COLUMNS": list(scraper_export.COLUMNS),
            "signal_score": scraper_outreach.signal_score,
            "build_angle": scraper_outreach.build_angle,
            "summarize_evidence": scraper_outreach.summarize_evidence,
        }
    finally:
        # Drop whatever the scraper put in sys.modules, then restore the
        # backend's own modules exactly as they were.
        for name in _SHADOWED:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
        try:
            sys.path.remove(SCRAPER_DIR)
        except ValueError:
            pass


try:
    _loaded = _load_from_scraper()
    SCRAPER_AVAILABLE = True
except Exception as exc:  # pragma: no cover - only on a broken deploy
    logger.error("Scraper package not importable from %s: %s", SCRAPER_DIR, exc)
    SCRAPER_AVAILABLE = False
    _loaded = {}

COUNTRIES: list = _loaded.get("COUNTRIES", ["USA", "Australia"])
NICHES: list = _loaded.get("NICHES", [])
SIGNAL_SLUGS: list = _loaded.get("SIGNAL_SLUGS", [])
SIGNAL_WEIGHTS: dict = _loaded.get("SIGNAL_WEIGHTS", {})
MIN_SIGNAL_SCORE: int = _loaded.get("MIN_SIGNAL_SCORE", 8)
MIN_BLOG_ARTICLES: int = _loaded.get("MIN_BLOG_ARTICLES", 3)
DETECTOR_VERSION: str = _loaded.get("DETECTOR_VERSION", "unknown")
# The refresh cadence *is* the detection latency for install/uninstall
# events, so it must come from the scraper rather than be duplicated here.
STORE_FRESHNESS_DAYS: int = _loaded.get("STORE_FRESHNESS_DAYS", 7)
ANGLE_PRIORITY: list = _loaded.get("ANGLE_PRIORITY", [])
# Weekly scheduled job (scraper/weekly_run.py). The workflow cron mirrors these.
WEEKLY_RUN_WEEKDAY: int = _loaded.get("WEEKLY_RUN_WEEKDAY", 0)
WEEKLY_RUN_UTC_HOUR: int = _loaded.get("WEEKLY_RUN_UTC_HOUR", 2)
WEEKLY_RUN_UTC_MINUTE: int = _loaded.get("WEEKLY_RUN_UTC_MINUTE", 17)
WEEKLY_MONTHLY_CREDITS: int = _loaded.get("WEEKLY_MONTHLY_CREDITS", 200)
MANUAL_CREDIT_RESERVE: int = _loaded.get("MANUAL_CREDIT_RESERVE", 50)
SHEET_COLUMNS: list = _loaded.get("SHEET_COLUMNS", [])


def _missing_scraper(*_args, **_kwargs):
    raise RuntimeError(
        f"Scraper package not importable from {SCRAPER_DIR}. "
        "The backend shares scoring logic with the scraper and cannot build "
        "sheets without it."
    )


signal_score = _loaded.get("signal_score", lambda signals: len(signals or {}))
build_angle = _loaded.get("build_angle", _missing_scraper)
summarize_evidence = _loaded.get("summarize_evidence", lambda signals: {})


__all__ = [
    "COUNTRIES", "NICHES", "SIGNAL_SLUGS", "SIGNAL_WEIGHTS", "MIN_SIGNAL_SCORE",
    "STORE_FRESHNESS_DAYS",
    "WEEKLY_RUN_WEEKDAY", "WEEKLY_RUN_UTC_HOUR", "WEEKLY_RUN_UTC_MINUTE",
    "WEEKLY_MONTHLY_CREDITS", "MANUAL_CREDIT_RESERVE",
    "MIN_BLOG_ARTICLES", "DETECTOR_VERSION", "ANGLE_PRIORITY", "SHEET_COLUMNS",
    "SCRAPER_AVAILABLE", "signal_score", "build_angle", "summarize_evidence",
]
