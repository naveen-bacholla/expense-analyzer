"""X-API-Key authentication dependency (fail-closed; never hardcodes secrets)."""
from __future__ import annotations
import hmac
from fastapi import Header, HTTPException, Request
from app.config import settings

def verify_api_key(
    request: Request,
    x_api_key: str | None = Header(default=None, alias=settings.api_key_header),
) -> None:
    expected = getattr(request.app.state, "api_key", None)
    if not expected:
        expected = settings.configured_api_key
    if not expected:
        raise HTTPException(
            status_code=503,
            detail=f"Service authentication is not configured. Set {settings.api_key_env_var}.",
        )
    if not x_api_key:
        raise HTTPException(
            status_code=401,
            detail=f"Missing required {settings.api_key_header} header.",
        )
    if not hmac.compare_digest(x_api_key.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=403,
            detail=f"Invalid {settings.api_key_header} header.",
        )
