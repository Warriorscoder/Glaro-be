"""Sheet pricing — the single definition of what a sheet costs.

Keep in sync with `frontend/packages/core/src/pricing.ts`, which the marketing
site's price calculator uses. A drift between the two means the website quotes
one number and checkout charges another.

The price is worked out on every count and fixed on the order when the customer
clicks Continue (`orders.price_usd`).
"""

import math

RATE_PER_STORE_USD = 0.25
MIN_PRICE_USD = 29
CONTACT_SURCHARGE = 0.20


def price_sheet(total_rows: int, require_contact: bool) -> int:
    """Whole-dollar USD price. Contact email adds 20%. The size filter is free:
    our size is an estimate, not proven enough to charge for."""
    base = max(MIN_PRICE_USD, math.ceil(total_rows * RATE_PER_STORE_USD))
    # round() first so float noise (66 * 1.2 = 79.19999…) can't push ceil up a dollar.
    return math.ceil(round(base * (1 + (CONTACT_SURCHARGE if require_contact else 0)), 6))
