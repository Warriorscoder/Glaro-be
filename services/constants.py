"""Settings the backend needs. It no longer imports anything from the scraper,
which is not on the live server. Values marked * must match scraper/config.py.
"""

MARKETS = ["USA", "Australia"]                      # *
NICHES = ["Beauty", "Fashion", "Fitness", "Jewelry", "Pets", "Home", "Electronics", "Sports", "Other"]  # *

# A store not checked for this long is due a refresh. *
STORE_FRESHNESS_DAYS = 7

# Weekly run: Monday 02:17 UTC. Must match the workflow's cron. *
WEEKLY_RUN_WEEKDAY = 0
WEEKLY_RUN_UTC_HOUR = 2
WEEKLY_RUN_UTC_MINUTE = 17

# Google search credits a month. *
SEARCH_CREDITS = 250
WEEKLY_MONTHLY_CREDITS = 245
MANUAL_MONTHLY_CREDITS = 5

# The most stores one refresh may cover. *
REFRESH_CAP = 1000

SAMPLES = 5
SAMPLES_IN_FULL = 2
SAMPLE_VIEWS_A_DAY = 50
