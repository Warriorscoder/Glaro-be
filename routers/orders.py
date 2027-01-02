from fastapi import APIRouter, Depends
from supabase import Client

from dependencies import get_current_user, get_supabase
from models.requests import OrderRequest, RenameRequest
from services import order_service

router = APIRouter(prefix="/api/orders", tags=["Orders"])


@router.post("", status_code=201)
def create_order(req: OrderRequest, user: dict = Depends(get_current_user),
                 supabase: Client = Depends(get_supabase)):
    """Continue: freeze the matching stores and set the price."""
    return order_service.create_order(supabase, req, user)


@router.get("")
def library(user: dict = Depends(get_current_user), supabase: Client = Depends(get_supabase)):
    """Paid orders only, newest first."""
    return order_service.list_paid(supabase, user)


@router.get("/{order_id}")
def get_order(order_id: str, user: dict = Depends(get_current_user),
              supabase: Client = Depends(get_supabase)):
    """For the review page. Never includes the stores."""
    return order_service.own_order(supabase, order_id, user)


@router.patch("/{order_id}")
def rename(order_id: str, req: RenameRequest, user: dict = Depends(get_current_user),
           supabase: Client = Depends(get_supabase)):
    return order_service.rename(supabase, order_id, user, req.name)


@router.get("/{order_id}/rows")
def rows(order_id: str, user: dict = Depends(get_current_user),
         supabase: Client = Depends(get_supabase)):
    return order_service.paid_rows(supabase, order_id, user)


@router.get("/{order_id}/export.csv")
def export(order_id: str, user: dict = Depends(get_current_user),
           supabase: Client = Depends(get_supabase)):
    return order_service.export_csv(supabase, order_id, user)
