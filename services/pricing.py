"""Sheet pricing — the single definition of what a sheet costs.

Keep in sync with `frontend/packages/core/src/pricing.ts`, which the marketing
site's price calculator uses. A drift between the two means the website quotes
one number and checkout charges another.

Prices are never stored on `sheets`: a sheet's store count grows as inventory
does, so the price is computed from it whenever it's shown or charged. What a
buyer actually paid is snapshotted on `purchases.amount_usd`.
"""

import math
from typing import List, Optional, Sequence, Tuple

RATE_PER_STORE_USD = 0.25
MIN_PRICE_USD = 29
CONTACT_SURCHARGE = 0.20
# Per selected maturity tier; surcharges of every selected tier add together
# (growing + established = +45%).
MATURITY_SURCHARGE = {"seed": 0.0, "growing": 0.15, "established": 0.30}

_CONTACT_TOKENS = {"contact", "nocontact"}


def price_sheet(total_rows: int, require_contact: bool, maturity_tiers: Sequence[str] = ()) -> int:
    """Whole-dollar USD price. All surcharges add (contact + established = +50%)."""
    base = max(MIN_PRICE_USD, math.ceil(total_rows * RATE_PER_STORE_USD))
    surcharge = (CONTACT_SURCHARGE if require_contact else 0) + sum(
        MATURITY_SURCHARGE.get(t, 0) for t in set(maturity_tiers)
    )
    # round() first so float noise (66 * 1.2 = 79.19999…) can't push ceil up a dollar.
    return math.ceil(round(base * (1 + surcharge), 6))


def filters_from_sheet_key(query_hash: Optional[str]) -> Tuple[bool, List[str]]:
    """Recover the price-affecting filters from `sheet_service.sheet_key`.

    The key ends `…-<tier+tier|any>-<contact|nocontact>`. Niche and signal
    segments can contain hyphens, so read from the right. Keys without that
    tail (older scraper-built sheets: `niche-country-signals`) price with no
    surcharges. Older single-tier keys (`…-growing-…`) parse as one tier.
    """
    parts = (query_hash or "").rsplit("-", 2)
    if len(parts) < 3 or parts[-1] not in _CONTACT_TOKENS:
        return False, []
    tiers = sorted(t for t in parts[-2].split("+") if t in MATURITY_SURCHARGE)
    return parts[-1] == "contact", tiers
