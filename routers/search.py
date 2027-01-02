from fastapi import APIRouter, Depends
from supabase import Client

from dependencies import get_current_user, get_supabase
from models.requests import OrderRequest
from services import order_service

router = APIRouter(prefix="/api/search", tags=["Search"])


@router.post("/count")
def count(req: OrderRequest, user: dict = Depends(get_current_user),
          supabase: Client = Depends(get_supabase)):
    """How many stores match and what they cost. Called on every change."""
    return order_service.count(supabase, req)


@router.post("/samples")
def samples(req: OrderRequest, user: dict = Depends(get_current_user),
            supabase: Client = Depends(get_supabase)):
    """Five matches. Emails are masked here, and only two carry the full detail."""
    return order_service.samples(supabase, req, user)
