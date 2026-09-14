from pydantic import BaseModel, Field, validator
from typing import List, Optional

MATURITY_TIERS = ("seed", "growing", "established")


class SheetQuery(BaseModel):
    """Filters for assembling a sheet from stores already in the database.

    Qualification is maturity -> gap -> contact, in that order. `min_score` is
    weighted rather than a plain signal count: counting gaps equally qualifies
    ~96% of stores, because the two commonest gaps appear on ~80% of the market.
    """

    niches: List[str] = Field(default_factory=list)
    countries: List[str] = Field(default_factory=list)
    signals: List[str] = Field(
        default_factory=list,
        description="Signal slugs the store must be missing. Empty means any.",
    )

    min_score: Optional[int] = Field(
        None, description="Weighted signal score floor. Defaults to MIN_SIGNAL_SCORE (8)."
    )
    maturity_tiers: List[str] = Field(
        default_factory=list,
        description="Any of seed | growing | established. Empty means any tier. "
                    "Each selected tier adds its surcharge (services/pricing.py).",
    )
    require_contact: bool = Field(
        False, description="Only stores with a usable generic contact address."
    )

    persist: bool = Field(
        False, description="Upsert a sheet row so this selection can be purchased."
    )

    @validator("maturity_tiers")
    def _known_tiers(cls, tiers: List[str]) -> List[str]:
        # Reject rather than drop: an ignored tier would silently widen the
        # sheet and change its price.
        cleaned = sorted({t.strip().lower() for t in tiers if t and t.strip()})
        unknown = [t for t in cleaned if t not in MATURITY_TIERS]
        if unknown:
            raise ValueError(f"Unknown maturity tier(s): {', '.join(unknown)}")
        return cleaned


class PaddleTransactionRequest(BaseModel):
    """No amount field by design: the price is read from `sheets.price_usd`,
    so the client cannot choose what it pays."""

    sheet_id: str


class PaddleConfirmRequest(BaseModel):
    transaction_id: str
    sheet_id: str


class RenamePurchaseRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)

class SignalLabelRequest(BaseModel):
    """A human judgement on one detected signal, for the precision corpus."""

    signal_slug: str
    verdict: str = Field(..., description="correct | incorrect | unclear")
    note: Optional[str] = None


class ScraperRunRequest(BaseModel):
    """Mirrors the scraper CLI. Every flag here changed in the v2 rebuild."""

    niche: Optional[str] = None
    country: Optional[str] = None
    signals: List[str] = Field(default_factory=list)
    limit: int = 50
    concurrency: int = 3
    min_score: Optional[int] = None
    min_maturity: Optional[str] = None
    require_contact: bool = False
    urls_file: Optional[str] = None
    dry_run: bool = False
