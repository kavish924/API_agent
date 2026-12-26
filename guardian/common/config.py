"""Configuration, loaded from environment variables (and `.env` locally).

Secrets are never hardcoded. Secret values use `SecretStr` so they do not appear in
logs or reprs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GUARDIAN_",
        env_file=".env",
        env_file_encoding="utf-8",
        # `.env.example` ships empty values; an empty one must not shadow a real
        # value under another alias (GEMINI_API_KEY) or count as set.
        env_ignore_empty=True,
        extra="ignore",
    )

    # `DATABASE_URL` is the conventional name, so it is accepted without the prefix.
    database_url: str = Field(
        default="sqlite:///guardian.db",
        validation_alias=AliasChoices("DATABASE_URL", "GUARDIAN_DATABASE_URL"),
    )

    @field_validator("database_url", mode="after")
    @classmethod
    def _use_psycopg(cls, value: str) -> str:
        # Hosts such as Neon hand out `postgresql://`; the installed driver is psycopg 3.
        for prefix in ("postgres://", "postgresql://"):
            if value.startswith(prefix):
                return "postgresql+psycopg://" + value.removeprefix(prefix)
        return value

    # "cloudflare" inside the runner container (spec 09): blobs in R2, jobs as Workflow
    # instances, the pause switch in KV. "local" everywhere else.
    runtime: Literal["local", "cloudflare"] = "local"

    blob_dir: Path = Path(".guardian/blobs")
    # Local scratch space: unpacked SDK wheels for the agent's type checker.
    work_dir: Path = Path(".guardian/work")

    # Global pause flag (spec 00 F0.12): checked before any write to GitHub.
    paused: bool = False

    log_level: str = "INFO"

    llm_provider: str = "none"
    llm_model: str = ""
    # Google's own variable name is accepted too.
    gemini_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("GUARDIAN_GEMINI_API_KEY", "GEMINI_API_KEY"),
    )

    @field_validator("gemini_api_key", mode="after")
    @classmethod
    def _blank_key_is_missing(cls, value: SecretStr | None) -> SecretStr | None:
        return value if value is not None and value.get_secret_value().strip() else None

    # USD per million tokens for `llm_model`; defaults are Gemini 3.8 Flash's
    # introductory prices (to 2026-12-31). Thinking tokens count as output.
    llm_price_in_per_mtok: float = 0.75
    llm_price_out_per_mtok: float = 3.75

    # Tier 2 fixer (spec 05 F5.5): `agent` (spec 11) or `single-shot`.
    fix_mode: Literal["agent", "single-shot"] = "agent"
    # Changed lines allowed per finding in a model-written diff (F5.9).
    fix_line_cap: int = 40

    # Verification: "static" (interim L1/L2, no repo code runs), or the spec 06 two-phase
    # sandbox (L1-L3) on the local Docker engine ("docker") or in separate Cloudflare
    # containers ("cloudflare", only inside the runner container).
    verify_mode: Literal["static", "docker", "cloudflare"] = "static"

    # Agent fixer budgets (spec 11 F11.15, F11.16).
    agent_max_steps: int = 12
    agent_max_proposals: int = 3
    agent_max_tokens: int = 60_000
    agent_max_seconds: float = 120.0
    agent_run_cost_cap: float = 1.0

    # Optional token for reading public release data. Without it GitHub allows 60
    # requests an hour, which is enough for local use.
    github_token: SecretStr | None = None

    github_app_id: str | None = None
    github_private_key: SecretStr | None = None
    github_webhook_secret: SecretStr | None = None


def get_settings() -> Settings:
    """Build settings from the current environment. Cheap, so it is not cached."""
    return Settings()
