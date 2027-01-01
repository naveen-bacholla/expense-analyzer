"""FastAPI application entrypoint with X-API-Key auth and structured exception handling."""
from __future__ import annotations
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from app.api.health import router as health_router
from app.api.routes import router as analysis_router
from app.api.app_routes import router as app_router
from app.config import settings
from app.policies.safety import mask_own_account_aliases, mask_sensitive_text
from app.repositories.knowledge_repository import InMemoryKnowledgeRepository, KnowledgeRepository, build_default_synthetic_repository
from app.services.pipeline import TransactionIntelligencePipeline

def _register_exception_handlers(app: FastAPI) -> None:
    def _safe_err(msg: str) -> str:
        repo = getattr(app.state, 'repository', None)
        aliases = repo.get_own_account_aliases() if repo is not None else None
        return mask_own_account_aliases(mask_sensitive_text(msg) or '', aliases) or ''

    @app.exception_handler(HTTPException)
    async def http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": "http_error",
                "status_code": exc.status_code,
                "detail": _safe_err(str(exc.detail)),
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        sanitized = []
        for err in exc.errors():
            sanitized.append({
                "loc": [str(x) for x in err.get("loc", ())],
                "type": err.get("type", "validation_error"),
                "msg": _safe_err(str(err.get("msg", "Invalid input"))),
            })
        return JSONResponse(
            status_code=422,
            content={
                "error": "validation_error",
                "status_code": 422,
                "detail": "Request payload failed schema validation.",
                "issues": sanitized,
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(_request: Request, _exc: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=500,
            content={
                "error": "internal_error",
                "status_code": 500,
                "detail": "Unexpected internal error; no transaction data was modified.",
            },
        )

def create_app(
    repository: KnowledgeRepository | None = None,
    api_key: str | None = None,
) -> FastAPI:
    app = FastAPI(
        title="Transaction Intelligence Engine",
        version=settings.service_version,
        description=(
            "Isolated, stateless, deterministic transaction-intelligence prototype. "
            "Returns recommendations only; n8n retains final decision authority."
        ),
    )
    if repository is not None:
        repo = repository
    elif (kpath := settings.configured_knowledge_path) is not None:
        if not kpath.is_file():
            raise RuntimeError(f"Configured {settings.knowledge_path_env_var} file not found: {kpath}")
        repo = InMemoryKnowledgeRepository.from_json_file(kpath)
    else:
        repo = build_default_synthetic_repository()
    app.state.repository = repo
    le = None
    from pathlib import Path as _P
    if _P('/app/app_state').is_dir():
        from app.services.learning_engine import LearningEngine
        le = LearningEngine(_P('/app/app_state/expense_app.sqlite'), own_aliases=repo.get_own_account_aliases())
        app.state.learning_engine = le
    app.state.pipeline = TransactionIntelligencePipeline(repo, learning_engine=le)
    app.state.api_key = api_key
    _register_exception_handlers(app)
    app.include_router(health_router)
    app.include_router(analysis_router)
    app.include_router(app_router)
    return app

app = create_app()
