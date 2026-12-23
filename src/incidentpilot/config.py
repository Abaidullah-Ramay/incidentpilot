"""Runtime configuration loaded from environment variables (prefix ``INCIDENTPILOT_``) and an optional ``.env`` file.

Every limit that bounds agent execution lives here so that the API, CLI, evaluation and UI read the same values.
Server-side maxima cap anything a client asks for: a request can lower a budget but never raise it above these.
"""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ExecutionMode(StrEnum):
    """Which planner backs the "agent" investigator."""

    FIXTURE = "fixture"  # deterministic heuristic planner, no network, no LLM
    LIVE = "live"  # Anthropic Claude via the Messages API


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="INCIDENTPILOT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    mode: ExecutionMode = ExecutionMode.FIXTURE
    runtime_dir: Path = PROJECT_ROOT / ".runtime"

    # --- agent bounds (server-side maxima) ---
    max_tool_calls: int = Field(default=12, ge=1, le=40)
    max_duplicate_calls: int = Field(default=2, ge=0, le=5)
    max_no_progress_calls: int = Field(default=4, ge=1, le=10)
    deadline_seconds: float = Field(default=180.0, gt=0, le=900)
    max_concurrent_investigations: int = Field(default=2, ge=1, le=8)

    # --- live provider (Anthropic) ---
    # Read from the conventional ANTHROPIC_API_KEY variable (no prefix) so the SDK and this app agree.
    anthropic_api_key: SecretStr | None = Field(default=None, validation_alias="ANTHROPIC_API_KEY")
    anthropic_model: str = "claude-opus-5-5"
    anthropic_effort: str = Field(default="medium", pattern="^(low|medium|high|xhigh|max)$")
    anthropic_max_output_tokens: int = Field(default=8000, ge=512, le=64000)
    anthropic_timeout_seconds: float = Field(default=90.0, gt=0, le=600)
    anthropic_max_retries: int = Field(default=2, ge=0, le=5)
    anthropic_refusal_fallback: bool = True
    max_run_tokens: int = Field(default=400_000, ge=10_000)
    max_run_cost_usd: float = Field(default=1.00, gt=0, le=20)

    # --- servers ---
    api_host: str = "127.0.0.1"
    api_port: int = 8105
    ui_host: str = "127.0.0.1"
    ui_port: int = 8505
    api_base_url: str = "http://127.0.0.1:8105"

    @property
    def dataset_path(self) -> Path:
        return self.runtime_dir / "dataset.sqlite"

    @property
    def runs_path(self) -> Path:
        return self.runtime_dir / "runs.sqlite"

    @property
    def live_credentials_present(self) -> bool:
        return self.anthropic_api_key is not None and bool(self.anthropic_api_key.get_secret_value().strip())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
