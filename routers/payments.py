from typing import Optional

from fastapi import APIRouter, Depends, Header, Request
from fastapi.concurrency import run_in_threadpool
from supabase import Client

from config import Settings, get_settings
from dependencies import get_current_user, get_supabase
from services import payment_service

router = APIRouter(prefix="/api", tags=["Payments"])

# Plain `def` routes: the database and Paddle clients block, so FastAPI runs
# these in worker threads instead of stalling every other request.


@router.post("/orders/{order_id}/checkout")
def open_checkout(
    order_id: str,
    user: dict = Depends(get_current_user),
    supabase: Client = Depends(get_supabase),
    settings: Settings = Depends(get_settings),
):
    """What Paddle.js needs to open checkout for this order."""
    return payment_service.open_checkout(supabase, order_id, user, settings)


@router.post("/orders/{order_id}/confirm")
def confirm(
    order_id: str,
    user: dict = Depends(get_current_user),
    supabase: Client = Depends(get_supabase),
    settings: Settings = Depends(get_settings),
):
    return payment_service.confirm(supabase, order_id, user, settings)


@router.post("/webhooks/paddle")
async def paddle_webhook(
    request: Request,
    paddle_signature: Optional[str] = Header(None),
    supabase: Client = Depends(get_supabase),
    settings: Settings = Depends(get_settings),
):
    """Paddle notifications. Unauthenticated — trust comes from the signature."""
    raw_body = await request.body()
    return await run_in_threadpool(
        payment_service.handle_webhook, raw_body, paddle_signature, supabase, settings)
