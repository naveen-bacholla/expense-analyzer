"""Runtime configuration for the isolated Transaction Intelligence prototype."""
from __future__ import annotations
import os
from dataclasses import dataclass, field
from pathlib import Path

@dataclass(frozen=True)
class Settings:
    service_name: str = "expense-analyzer-api"
    service_version: str = "0.1.0"
    api_version: str = "v1"
    schema_version: str = "1.0.0"
    environment: str = "prototype-isolated"
    base_currency: str = "EUR"
    timezone: str = "Europe/Berlin"
    duplicate_window_days: int = 3
    amount_tolerance: float = 0.005
    max_batch_size: int = 500
    bind_host: str = "127.0.0.1"
    bind_port: int = 8080
    api_key_header: str = "X-API-Key"
    api_key_env_var: str = "ENGINE_API_KEY"
    knowledge_path_env_var: str = "ENGINE_KNOWLEDGE_PATH"
    allow_external_ai: bool = False
    allow_ledger_writes: bool = False
    allow_telegram_send: bool = False
    allow_auto_knowledge_promotion: bool = False
    calibrated_confidence_enabled: bool = False
    final_decision_authority: str = "n8n"
    project_root: Path = field(default_factory=lambda: Path(__file__).resolve().parent.parent)

    @property
    def schemas_dir(self) -> Path:
        return self.project_root / "schemas"

    @property
    def configured_api_key(self) -> str | None:
        val = os.getenv(self.api_key_env_var, "").strip()
        return val or None

    @property
    def configured_knowledge_path(self) -> Path | None:
        val = os.getenv(self.knowledge_path_env_var, "").strip()
        return Path(val) if val else None

settings = Settings()
