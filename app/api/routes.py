"""Stateless transaction-analysis endpoints protected by X-API-Key authentication."""
from __future__ import annotations
from fastapi import APIRouter, Depends, HTTPException, Request
from app.api.auth import verify_api_key
from app.config import settings
from app.models.analysis import AnalysisResponse, BatchAnalysisResponse
from app.models.transaction import BatchAnalyzeRequest, TransactionRequest
from app.services.pipeline import TransactionIntelligencePipeline

router = APIRouter(prefix="/v1", tags=["analysis"], dependencies=[Depends(verify_api_key)])

def get_pipeline(request: Request) -> TransactionIntelligencePipeline:
    return request.app.state.pipeline

@router.post("/analyze", response_model=AnalysisResponse)
def analyze_transaction(
    payload: TransactionRequest,
    pipeline: TransactionIntelligencePipeline = Depends(get_pipeline),
) -> AnalysisResponse:
    return pipeline.analyze_one(payload)

@router.post("/analyze/batch", response_model=BatchAnalysisResponse)
def analyze_batch(
    payload: BatchAnalyzeRequest,
    pipeline: TransactionIntelligencePipeline = Depends(get_pipeline),
) -> BatchAnalysisResponse:
    if len(payload.transactions) > settings.max_batch_size:
        raise HTTPException(status_code=422, detail=f"Batch exceeds max size of {settings.max_batch_size}.")
    return pipeline.analyze_batch(payload)
