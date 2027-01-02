from typing import List, Literal, Optional

from pydantic import BaseModel, Field, constr, validator


class OrderRequest(BaseModel):
    """What the customer picked. No price and no store count: the server sets both."""

    signals: List[str] = Field(..., min_items=1, max_items=20)
    match: Literal["all", "any"] = "all"
    niches: List[str] = Field(default_factory=list, max_items=20)
    countries: List[Literal["USA", "Australia"]] = Field(default_factory=list)
    maturity_tiers: List[Literal["seed", "growing", "established"]] = Field(default_factory=list)
    require_contact: bool = False

    class Config:
        # An ignored filter would sell the customer something they did not ask for.
        extra = "forbid"

    @validator("signals", "niches", "countries", "maturity_tiers")
    def _no_repeats(cls, values):
        return list(dict.fromkeys(values))


class RenameRequest(BaseModel):
    name: constr(strip_whitespace=True, min_length=1, max_length=255)


class SignalUpdate(BaseModel):
    """Only the fields sent are changed. The slug is fixed: the scraper uses it."""

    name: Optional[constr(max_length=80)] = None
    group_name: Optional[Literal["Retention", "Trust and conversion", "Traffic"]] = None
    what_it_means: Optional[constr(max_length=1000)] = None
    what_to_sell: Optional[constr(max_length=1000)] = None
    limits: Optional[constr(max_length=1000)] = None
    technical_note: Optional[constr(max_length=2000)] = None
    is_active: Optional[bool] = None

    class Config:
        extra = "forbid"


class AdminAdd(BaseModel):
    email: constr(strip_whitespace=True, min_length=3, max_length=320)


class SignalLabelRequest(BaseModel):
    """A human judgement on one detected signal, for the precision corpus."""

    signal_slug: str
    verdict: str = Field(..., description="correct | incorrect | unclear")
    note: Optional[str] = None


class StoreUpdate(BaseModel):
    """Admin corrections. The scraper never overrides them."""

    niche: Optional[Literal["Beauty", "Fashion", "Fitness", "Jewelry", "Pets", "Home",
                            "Electronics", "Sports", "Other"]] = None
    country: Optional[Literal["USA", "Australia"]] = None
    hidden: Optional[bool] = None

    class Config:
        extra = "forbid"


class JobRequest(BaseModel):
    """A scraper job for GitHub Actions. Only `discover` spends search credits."""

    job: Literal["weekly", "discover", "refresh", "recheck", "rescore"]
    niche: Optional[Literal["Beauty", "Fashion", "Fitness", "Jewelry", "Pets", "Home",
                            "Electronics", "Sports"]] = None
    country: Optional[Literal["USA", "Australia"]] = None
    credits: int = Field(0, ge=0, le=5)
    limit: int = Field(200, ge=1, le=1000)
