"""Health and version endpoints."""
from __future__ import annotations
from fastapi import APIRouter
from app.config import settings
from app.policies.safety import build_governance_metadata
from app.policies.taxonomy import APPROVED_EXPENSE_CATEGORIES, TransactionType

router = APIRouter(tags=["system"])

@router.get("/health")
def health() -> dict[str, object]:
    return {
        "status": "ok",
        "service": settings.service_name,
        "environment": settings.environment,
        "governance": build_governance_metadata(),
    }

@router.get("/version")
def version() -> dict[str, object]:
    return {
        "service": settings.service_name,
        "version": settings.service_version,
        "api_version": settings.api_version,
        "schema_version": settings.schema_version,
        "approved_categories_count": len(APPROVED_EXPENSE_CATEGORIES),
        "transaction_types": [t.value for t in TransactionType],
        "calibrated_confidence_enabled": settings.calibrated_confidence_enabled,
    }
