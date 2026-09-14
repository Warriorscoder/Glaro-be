from typing import Optional

from fastapi import APIRouter, Depends, Header, Request
from supabase import Client

from config import Settings, get_settings
from dependencies import get_current_user, get_supabase
from models.requests import PaddleConfirmRequest, PaddleTransactionRequest
from models.responses import PaddleTransactionResponse, VerificationResponse
from services import payment_service

router = APIRouter(prefix="/api", tags=["Payments"])


@router.post("/paddle/transaction", response_model=PaddleTransactionResponse)
async def create_paddle_transaction(
    req: PaddleTransactionRequest,
    user: dict = Depends(get_current_user),
    supabase: Client = Depends(get_supabase),
    settings: Settings = Depends(get_settings),
):
    """Create a Paddle transaction priced from the sheet. Returns the id Paddle.js opens."""
    return await payment_service.create_paddle_transaction(req, user, supabase, settings)


@router.post("/paddle/confirm", response_model=VerificationResponse)
async def confirm_paddle_transaction(
    req: PaddleConfirmRequest,
    user: dict = Depends(get_current_user),
    supabase: Client = Depends(get_supabase),
    settings: Settings = Depends(get_settings),
):
    """Verify a completed checkout with Paddle and record the purchase."""
    return await payment_service.confirm_paddle_transaction(req, user, supabase, settings)


@router.post("/webhooks/paddle")
async def paddle_webhook(
    request: Request,
    paddle_signature: Optional[str] = Header(None),
    supabase: Client = Depends(get_supabase),
    settings: Settings = Depends(get_settings),
):
    """Paddle notifications. Unauthenticated — trust comes from the signature."""
    raw_body = await request.body()
    return await payment_service.handle_paddle_webhook(raw_body, paddle_signature, supabase, settings)
