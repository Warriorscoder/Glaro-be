from pydantic import BaseModel, Field
from typing import List, Optional
from datetime import datetime


class SheetRow(BaseModel):
    """One store on a sheet. Evidence travels with the row because
    verifiability is what the product is sold on."""

    store_id: str
    store_name: str
    url: Optional[str] = None
    domain: Optional[str] = None
    country: Optional[str] = None
    niche: Optional[str] = None
    maturity_tier: Optional[str] = None
    maturity_score: Optional[int] = None
    product_count: Optional[int] = None
    avg_price_usd: Optional[float] = None
    currency: Optional[str] = None
    contact_email: Optional[str] = None
    contact_source: Optional[str] = None
    signals: List[str] = Field(default_factory=list)
    signal_count: int = 0
    signal_score: int = 0
    evidence: dict = Field(default_factory=dict)
    angle: Optional[str] = None
    last_checked_at: Optional[str] = None


class PreviewResponse(BaseModel):
    sheet_id: Optional[str] = None
    items: List[SheetRow]
    total_count: int
    # Computed by services/pricing.py from total_count and the filters — never stored.
    price_usd: Optional[int] = None
    niches: List[str] = Field(default_factory=list)
    countries: List[str] = Field(default_factory=list)
    signals: List[str] = Field(default_factory=list)


class PaddleTransactionResponse(BaseModel):
    transaction_id: str
    client_token: str
    environment: str
    customer_email: Optional[str] = None


class VerificationResponse(BaseModel):
    success: bool
    message: str
    sheet_id: Optional[str] = None


class PurchaseItem(BaseModel):
    id: str
    sheet_id: str
    niche: Optional[str] = None
    country: Optional[str] = None
    signals: List[str] = Field(default_factory=list)
    total_rows: int = 0
    # What the buyer paid (purchases.amount_usd), not the sheet's current price.
    price_usd: Optional[float] = None
    payment_method: Optional[str] = None
    purchase_date: datetime