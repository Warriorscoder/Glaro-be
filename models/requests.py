from pydantic import BaseModel, Field
from typing import List, Optional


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
    min_maturity: Optional[str] = Field(
        None, description="seed | growing | established"
    )
    require_contact: bool = Field(
        False, description="Only stores with a usable generic contact address."
    )

    persist: bool = Field(
        False, description="Upsert a sheet row so this selection can be purchased."
    )


class RazorpayOrderRequest(BaseModel):
    sheet_id: str
    amount: int = Field(..., description="Amount in paise")
    currency: str = "INR"


class StripeIntentRequest(BaseModel):
    sheet_id: str
    amount: int = Field(..., description="Amount in cents")
    currency: str = "usd"


class RazorpayVerifyRequest(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str
    sheet_id: str


class StripeConfirmRequest(BaseModel):
    payment_intent_id: str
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
