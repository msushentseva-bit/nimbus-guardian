"""Runtime configuration and Secret Manager loader for Nimbus Connect Guardian.

All environment-dependent settings live here. Project IDs, locations, and secrets
are never hardcoded in application code; local development reads from a gitignored
`.env` file and cloud deployments inject environment variables plus Secret Manager.
"""

from __future__ import annotations

import functools
import logging
import os
import secrets
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"

# Load `.env` from project root if present without clobbering explicit env vars.
load_dotenv(PROJECT_ROOT / ".env", override=False)

_EPHEMERAL_DEV_SALT: str | None = None


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw.strip())


def _fetch_secret_from_gcp(project_id: str, secret_name: str) -> str | None:
    """Fetch the latest version of a secret from Google Cloud Secret Manager."""
    if not project_id:
        logger.warning(
            "USE_SECRET_MANAGER is enabled but GOOGLE_CLOUD_PROJECT is unset; "
            "falling back to local environment for secret '%s'.",
            secret_name,
        )
        return None
    try:
        from google.cloud import secretmanager

        client = secretmanager.SecretManagerServiceClient()
        resource_name = f"projects/{project_id}/secrets/{secret_name}/versions/latest"
        response = client.access_secret_version(request={"name": resource_name})
        payload = response.payload.data.decode("utf-8").strip()
        return payload or None
    except Exception:
        logger.warning(
            "Failed to read secret '%s' from Secret Manager; falling back.",
            secret_name,
            exc_info=True,
        )
        return None


def resolve_log_hash_salt(
    *,
    use_secret_manager: bool | None = None,
    project_id: str | None = None,
    secret_name: str | None = None,
    env_salt: str | None = None,
) -> str:
    """Resolve the HMAC salt used to hash customer identifiers in structured logs.

    Resolution order:
    1. Google Cloud Secret Manager when ``USE_SECRET_MANAGER=true``.
    2. ``LOG_HASH_SALT`` environment variable when non-empty.
    3. Process-scoped ephemeral random salt for local dev / offline tests (never a
       hardcoded constant), emitting a warning log once.
    """
    global _EPHEMERAL_DEV_SALT

    use_sm = (
        _env_bool("USE_SECRET_MANAGER", False)
        if use_secret_manager is None
        else use_secret_manager
    )
    proj = (
        os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
        if project_id is None
        else project_id.strip()
    )
    sec_name = (
        os.getenv("LOG_HASH_SALT_SECRET_NAME", "guardian-log-hash-salt").strip()
        if secret_name is None
        else secret_name.strip()
    )

    if use_sm:
        fetched = _fetch_secret_from_gcp(proj, sec_name)
        if fetched:
            return fetched

    candidate = (
        os.getenv("LOG_HASH_SALT", "").strip() if env_salt is None else env_salt.strip()
    )
    if candidate:
        return candidate

    if _EPHEMERAL_DEV_SALT is None:
        _EPHEMERAL_DEV_SALT = secrets.token_hex(32)
        logger.warning(
            "LOG_HASH_SALT is unset and Secret Manager is disabled; generated an "
            "ephemeral process-scoped salt for local development/testing."
        )
    return _EPHEMERAL_DEV_SALT


class GuardianConfig(BaseModel):
    """Typed, immutable runtime configuration snapshot."""

    model_config = ConfigDict(frozen=True)

    # Cloud & GenAI platform
    google_cloud_project: str = Field(default="")
    google_cloud_location: str = Field(default="global")
    google_genai_use_enterprise: bool = Field(default=True)

    # Strategic model routing (Pro coordinator, Flash specialists & extractor)
    coordinator_model: str = Field(default="gemini-3.1-pro-preview")
    specialist_model: str = Field(default="gemini-3.8-flash")
    extractor_model: str = Field(default="gemini-3.8-flash")
    # Note: in google-genai on Gemini 3, max_output_tokens caps thoughts + output
    # tokens combined (~200-310 thought tokens at thinking_level="low"), so 700
    # prevents truncating tool calls or replies while prompt rules cap visible words.
    coordinator_max_output_tokens: int = Field(default=700, ge=64)
    thinking_level: Literal["low", "medium", "high"] = Field(default="low")

    # Persistence & optional Google Cloud integrations
    profile_store_backend: Literal["sqlite", "firestore"] = Field(default="sqlite")
    sqlite_db_path: str = Field(default=".local/guardian.db")
    session_db_url: str = Field(default="sqlite+aiosqlite:///.local/sessions.db")
    firestore_database: str = Field(default="(default)")
    use_secret_manager: bool = Field(default=False)
    log_hash_salt_secret_name: str = Field(default="guardian-log-hash-salt")
    enable_cloud_dlp: bool = Field(default=False)
    enable_cloud_trace: bool = Field(default=False)

    # Context compaction thresholds (sized so early turns never trigger compaction)
    compaction_token_threshold: int = Field(default=12000, ge=100)
    compaction_interval_turns: int = Field(default=10, ge=1)
    compaction_overlap_size: int = Field(default=1, ge=0)

    # Knowledge Base / Runbook RAG settings
    runbook_rag_backend: Literal["local", "vertex_embeddings"] = Field(default="local")
    runbook_db_path: str = Field(default=".local/runbooks.db")
    embedding_model: str = Field(default="gemini-embedding-001")
    embedding_location: str = Field(default="us-central1")

    # Demo UI debug endpoints
    enable_demo_debug_routes: bool = Field(default=False)

    def get_log_hash_salt(self) -> str:
        """Return the resolved HMAC log-hashing salt."""
        return resolve_log_hash_salt(
            use_secret_manager=self.use_secret_manager,
            project_id=self.google_cloud_project,
            secret_name=self.log_hash_salt_secret_name,
        )


def load_config() -> GuardianConfig:
    """Build a ``GuardianConfig`` directly from current environment variables."""
    backend_raw = os.getenv("PROFILE_STORE_BACKEND", "sqlite").strip().lower()
    backend: Literal["sqlite", "firestore"] = (
        "firestore" if backend_raw == "firestore" else "sqlite"
    )
    rag_raw = os.getenv("RUNBOOK_RAG_BACKEND", "local").strip().lower()
    rag_backend: Literal["local", "vertex_embeddings"] = (
        "vertex_embeddings" if rag_raw == "vertex_embeddings" else "local"
    )
    thinking_raw = os.getenv("THINKING_LEVEL", "low").strip().lower()
    thinking_lvl: Literal["low", "medium", "high"] = (
        thinking_raw if thinking_raw in {"low", "medium", "high"} else "low"  # type: ignore[assignment]
    )
    return GuardianConfig(
        google_cloud_project=os.getenv("GOOGLE_CLOUD_PROJECT", "").strip(),
        google_cloud_location=os.getenv("GOOGLE_CLOUD_LOCATION", "global").strip()
        or "global",
        google_genai_use_enterprise=_env_bool("GOOGLE_GENAI_USE_ENTERPRISE", True),
        coordinator_model=(
            os.getenv("COORDINATOR_MODEL", "gemini-3.1-pro-preview").strip()
            or "gemini-3.1-pro-preview"
        ),
        specialist_model=(
            os.getenv("SPECIALIST_MODEL", "gemini-3.8-flash").strip()
            or "gemini-3.8-flash"
        ),
        extractor_model=(
            os.getenv("EXTRACTOR_MODEL", "gemini-3.8-flash").strip()
            or "gemini-3.8-flash"
        ),
        coordinator_max_output_tokens=_env_int("COORDINATOR_MAX_OUTPUT_TOKENS", 700),
        thinking_level=thinking_lvl,
        profile_store_backend=backend,
        sqlite_db_path=(
            os.getenv("SQLITE_DB_PATH", ".local/guardian.db").strip()
            or ".local/guardian.db"
        ),
        session_db_url=(
            os.getenv(
                "SESSION_DB_URL", "sqlite+aiosqlite:///.local/sessions.db"
            ).strip()
            or "sqlite+aiosqlite:///.local/sessions.db"
        ),
        firestore_database=(
            os.getenv("FIRESTORE_DATABASE", "(default)").strip() or "(default)"
        ),
        use_secret_manager=_env_bool("USE_SECRET_MANAGER", False),
        log_hash_salt_secret_name=(
            os.getenv("LOG_HASH_SALT_SECRET_NAME", "guardian-log-hash-salt").strip()
            or "guardian-log-hash-salt"
        ),
        enable_cloud_dlp=_env_bool("ENABLE_CLOUD_DLP", False),
        enable_cloud_trace=_env_bool("ENABLE_CLOUD_TRACE", False),
        compaction_token_threshold=_env_int("COMPACTION_TOKEN_THRESHOLD", 12000),
        compaction_interval_turns=_env_int("COMPACTION_INTERVAL_TURNS", 10),
        compaction_overlap_size=_env_int("COMPACTION_OVERLAP_SIZE", 1),
        runbook_rag_backend=rag_backend,
        runbook_db_path=(
            os.getenv("RUNBOOK_DB_PATH", ".local/runbooks.db").strip()
            or ".local/runbooks.db"
        ),
        embedding_model=(
            os.getenv("EMBEDDING_MODEL", "gemini-embedding-001").strip()
            or "gemini-embedding-001"
        ),
        embedding_location=(
            os.getenv("EMBEDDING_LOCATION", "us-central1").strip() or "us-central1"
        ),
        enable_demo_debug_routes=_env_bool("ENABLE_DEMO_DEBUG_ROUTES", False),
    )


@functools.lru_cache(maxsize=1)
def get_config() -> GuardianConfig:
    """Return cached process configuration (call ``get_config.cache_clear()`` in tests)."""
    return load_config()


# Module-level convenience constants for agent wiring
_DEFAULT_CFG = get_config()
COORDINATOR_MODEL: str = _DEFAULT_CFG.coordinator_model
SPECIALIST_MODEL: str = _DEFAULT_CFG.specialist_model
EXTRACTOR_MODEL: str = _DEFAULT_CFG.extractor_model
COORDINATOR_MAX_OUTPUT_TOKENS: int = _DEFAULT_CFG.coordinator_max_output_tokens
THINKING_LEVEL: str = _DEFAULT_CFG.thinking_level
COMPACTION_TOKEN_THRESHOLD: int = _DEFAULT_CFG.compaction_token_threshold
COMPACTION_INTERVAL_TURNS: int = _DEFAULT_CFG.compaction_interval_turns
COMPACTION_OVERLAP_SIZE: int = _DEFAULT_CFG.compaction_overlap_size
