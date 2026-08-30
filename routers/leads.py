from fastapi import APIRouter, Depends
from supabase import Client

from dependencies import get_supabase
from models.requests import SheetQuery
from models.responses import PreviewResponse
from services import sheet_service

router = APIRouter(prefix="/api", tags=["Sheets"])


@router.post("/sheet-preview", response_model=PreviewResponse)
async def sheet_preview(
    query: SheetQuery,
    supabase: Client = Depends(get_supabase),
):
    """Preview a sheet: qualified rows, total count, and pricing.

    Set `persist` to write the sheet definition so it can be checked out.
    """
    return await sheet_service.get_preview(supabase, query)
