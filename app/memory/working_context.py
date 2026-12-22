"""Session-scoped working context stored synchronously in ADK session state.

Facts recorded during a turn via ``record_context_fact`` are written here
immediately so they are visible later in the same turn, and override durable
profile facts on key conflict when merged.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app.plugins.redaction import scrub_text
from app.tools.schemas import FACT_VOCABULARY

WORKING_CONTEXT_KEY = "working_context_facts"
RESOLVED_FAULTS_KEY = "session_resolved_faults"


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_and_coerce_fact(
    fact_key: str, raw_value: Any
) -> tuple[bool, Any, str | None]:
    """Validate ``fact_key`` and coerce ``raw_value`` against the closed 10-key vocabulary.

    Returns ``(is_valid, canonical_value, recovery_hint_if_invalid)``.
    """
    norm_key = str(fact_key).strip().lower()
    if norm_key not in FACT_VOCABULARY:
        valid_keys = ", ".join(sorted(FACT_VOCABULARY.keys()))
        return (
            False,
            None,
            f"Unknown fact_key '{fact_key}'. Allowed keys: {valid_keys}.",
        )

    allowed = FACT_VOCABULARY[norm_key]
    if isinstance(allowed[0], bool):
        if isinstance(raw_value, bool):
            return True, raw_value, None
        if isinstance(raw_value, str):
            low = raw_value.strip().lower()
            if low == "true":
                return True, True, None
            if low == "false":
                return True, False, None
        return (
            False,
            None,
            f"Invalid boolean fact_value '{raw_value}' for '{norm_key}'. "
            "Pass 'true' or 'false'.",
        )

    # Enum key (`property_size` or `dead_zones`)
    if isinstance(raw_value, str):
        norm_val = raw_value.strip().lower()
        if norm_val in allowed:
            return True, norm_val, None
    allowed_str = ", ".join(str(v) for v in allowed)
    return (
        False,
        None,
        f"Invalid enum fact_value '{raw_value}' for '{norm_key}'. "
        f"Allowed values: {allowed_str}.",
    )


def write_working_fact(
    session_state: dict[str, Any],
    *,
    customer_id: str,
    fact_key: str,
    value: Any,
    source_quote: str,
    confidence: float = 0.95,
    captured_at: str | None = None,
) -> dict[str, Any]:
    """Scrub PII from ``source_quote`` and write a fact synchronously into session state."""
    norm_cust = customer_id.strip().upper()
    norm_key = fact_key.strip().lower()
    clean_quote = scrub_text(source_quote.strip())[:300]

    fact_entry: dict[str, Any] = {
        "key": norm_key,
        "value": value,
        "source_quote": clean_quote,
        "captured_at": captured_at or _utc_now_iso(),
        "confidence": float(max(0.0, min(1.0, confidence))),
        "source_layer": "session",
    }

    store = session_state.get(WORKING_CONTEXT_KEY)
    if not isinstance(store, dict):
        store = {}
    cust_bucket = dict(store.get(norm_cust) or {})
    cust_bucket[norm_key] = fact_entry
    store[norm_cust] = cust_bucket
    session_state[WORKING_CONTEXT_KEY] = store
    return fact_entry


def read_working_facts(
    session_state: dict[str, Any] | None, customer_id: str
) -> dict[str, dict[str, Any]]:
    """Return session-scoped facts recorded for ``customer_id``."""
    if not session_state:
        return {}
    norm_cust = customer_id.strip().upper()
    store = session_state.get(WORKING_CONTEXT_KEY)
    if not isinstance(store, dict):
        return {}
    bucket = store.get(norm_cust)
    if not isinstance(bucket, dict):
        return {}
    return {k: dict(v) for k, v in bucket.items()}


def merge_context_facts(
    durable_facts: list[dict[str, Any]],
    session_facts: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge durable profile facts with session working context (session wins on conflict)."""
    merged: dict[str, dict[str, Any]] = {}
    for df in durable_facts:
        entry = dict(df)
        entry["source_layer"] = "durable"
        merged[entry["key"]] = entry

    for key, sf in session_facts.items():
        entry = dict(sf)
        entry["source_layer"] = "session"
        merged[key] = entry

    return [merged[k] for k in sorted(merged.keys())]


def mark_session_fault_resolved(
    session_state: dict[str, Any], customer_id: str
) -> None:
    """Record in session state that ``customer_id``'s open fault was resolved this session."""
    norm_cust = customer_id.strip().upper()
    resolved = dict(session_state.get(RESOLVED_FAULTS_KEY) or {})
    resolved[norm_cust] = True
    session_state[RESOLVED_FAULTS_KEY] = resolved
    session_state["session_fault_raised"] = False


def is_session_fault_resolved(
    session_state: dict[str, Any] | None, customer_id: str
) -> bool:
    """Return ``True`` if ``customer_id``'s fault was explicitly resolved in this session."""
    if not session_state:
        return False
    norm_cust = customer_id.strip().upper()
    resolved = session_state.get(RESOLVED_FAULTS_KEY)
    return bool(isinstance(resolved, dict) and resolved.get(norm_cust))
