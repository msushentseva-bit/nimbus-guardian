"""Async background context-fact extractor (non-blocking durable memory writer).

Not a conversational agent: scheduled via ``asyncio.create_task`` after a turn
completes, tracked in a module task registry so shutdown and tests can await
``flush_pending_extractions()`` cleanly. Uses ``EXTRACTOR_MODEL`` with structured
JSON output constrained to the closed 10-key vocabulary, scrubs PII via
``app.plugins.redaction.scrub_text`` before extraction and persistence, merges
with synchronous working-context facts, and writes durably to ``profile_store``.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.config import EXTRACTOR_MODEL, get_config
from app.memory.profile_store import ProfileStore, get_profile_store
from app.memory.working_context import validate_and_coerce_fact
from app.plugins.greeting_guard import is_pure_greeting
from app.plugins.redaction import scrub_text
from app.tools.schemas import FactKey

logger = logging.getLogger(__name__)

_PENDING_TASKS: set[asyncio.Task[list[dict[str, Any]]]] = set()

_EXTRACTOR_SYSTEM_PROMPT = """You extract durable residential broadband usage facts from a single customer message.
Output ONLY facts explicitly stated or strongly implied by the customer's words, using the closed 10-key vocabulary:
- works_from_home: "true" | "false"
- heavy_evening_use: "true" | "false"
- multiple_users: "true" | "false"
- has_children: "true" | "false"
- gaming_household: "true" | "false"
- streaming_heavy: "true" | "false"
- runs_business: "true" | "false"
- smart_home: "true" | "false"
- property_size: "flat" | "small_house" | "large_house"
- dead_zones: "none" | "one_room" | "multiple_rooms"

Rules:
1. Never invent or guess unstated facts. If no usage facts are present, return an empty list.
2. Copy a short verbatim excerpt into source_quote, omitting any phone numbers, emails, postcodes, or account IDs.
3. Assign confidence between 0.5 and 1.0 based on how explicit the statement is.
"""


class ExtractedFactCandidate(BaseModel):
    """Structured output item constrained to the closed 10-key vocabulary."""

    model_config = ConfigDict(extra="forbid")

    key: FactKey = Field(..., description="One of the 10 closed-vocabulary fact keys.")
    value: str = Field(
        ...,
        description="'true'/'false' for boolean keys, or exact allowed enum string.",
    )
    source_quote: str = Field(
        ...,
        min_length=1,
        max_length=240,
        description="Short customer quote supporting this fact (no PII).",
    )
    confidence: float = Field(
        default=0.85,
        ge=0.0,
        le=1.0,
        description="Extraction confidence in [0.0, 1.0].",
    )


class ExtractionResponse(BaseModel):
    """Top-level structured JSON response returned by ``EXTRACTOR_MODEL``."""

    model_config = ConfigDict(extra="forbid")

    facts: list[ExtractedFactCandidate] = Field(default_factory=list)


LlmExtractFn = Callable[[str], Awaitable[list[ExtractedFactCandidate]]]


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@functools.lru_cache(maxsize=1)
def _get_genai_client() -> Any:
    from google import genai

    return genai.Client()


async def _call_extractor_llm(scrubbed_message: str) -> list[ExtractedFactCandidate]:
    """Call ``EXTRACTOR_MODEL`` via ``google-genai`` with structured JSON schema output."""
    from google.genai import types

    cfg = get_config()
    model_id = cfg.extractor_model or EXTRACTOR_MODEL

    def _sync_generate() -> list[ExtractedFactCandidate]:
        client = _get_genai_client()
        response = client.models.generate_content(
            model=model_id,
            contents=f"Customer message:\n{scrubbed_message}",
            config=types.GenerateContentConfig(
                system_instruction=_EXTRACTOR_SYSTEM_PROMPT,
                response_mime_type="application/json",
                response_schema=ExtractionResponse,
                temperature=0.0,
                thinking_config=types.ThinkingConfig(
                    thinking_level=cfg.thinking_level,  # type: ignore[arg-type]
                    include_thoughts=False,
                ),
            ),
        )
        raw_text = (response.text or "").strip()
        if not raw_text:
            return []
        parsed = ExtractionResponse.model_validate_json(raw_text)
        return list(parsed.facts)

    return await asyncio.to_thread(_sync_generate)


async def extract_and_persist(
    customer_id: str,
    customer_message: str,
    *,
    working_facts: dict[str, dict[str, Any]] | None = None,
    profile_store: ProfileStore | None = None,
    llm_extract_fn: LlmExtractFn | None = None,
) -> list[dict[str, Any]]:
    """Extract durable usage facts, scrub PII, merge with working context, and persist.

    Safe to call directly (awaited) or via ``schedule_background_extraction``
    (fire-and-forget tracked background task).
    """
    norm_cust = customer_id.strip().upper()
    store = profile_store or get_profile_store()

    # Scrub PII BEFORE sending text to the extractor LLM (defense in depth)
    scrubbed_msg = scrub_text(customer_message.strip())

    # Skip extractor LLM completely on pure greetings / pleasantries
    if is_pure_greeting(scrubbed_msg) and not working_facts:
        return store.get_facts(norm_cust)

    extracted_candidates: list[ExtractedFactCandidate] = []
    if scrubbed_msg and not is_pure_greeting(scrubbed_msg):
        extractor = llm_extract_fn or _call_extractor_llm
        try:
            extracted_candidates = await extractor(scrubbed_msg)
        except Exception:
            logger.warning(
                "Background fact extraction LLM call failed for customer hash; "
                "still persisting any synchronous working_context facts.",
                exc_info=True,
            )

    now_iso = _utc_now_iso()
    merged_by_key: dict[str, dict[str, Any]] = {}

    for cand in extracted_candidates:
        ok, canonical_val, _ = validate_and_coerce_fact(cand.key, cand.value)
        if not ok:
            continue
        merged_by_key[cand.key] = {
            "key": cand.key,
            "value": canonical_val,
            "source_quote": scrub_text(cand.source_quote.strip())[:300],
            "captured_at": now_iso,
            "confidence": float(cand.confidence),
        }

    # Synchronous working-context facts win on conflict and are also persisted durably
    for key, wf in (working_facts or {}).items():
        ok, canonical_val, _ = validate_and_coerce_fact(key, wf.get("value"))
        if not ok:
            continue
        merged_by_key[key] = {
            "key": key,
            "value": canonical_val,
            "source_quote": scrub_text(str(wf.get("source_quote", "")).strip())[:300],
            "captured_at": str(wf.get("captured_at") or now_iso),
            "confidence": float(wf.get("confidence", 0.95)),
        }

    if not merged_by_key:
        return store.get_facts(norm_cust)

    to_persist = [merged_by_key[k] for k in sorted(merged_by_key.keys())]
    return store.upsert_facts(norm_cust, to_persist)


def schedule_background_extraction(
    customer_id: str,
    customer_message: str,
    *,
    working_facts: dict[str, dict[str, Any]] | None = None,
    profile_store: ProfileStore | None = None,
    llm_extract_fn: LlmExtractFn | None = None,
) -> asyncio.Task[list[dict[str, Any]]]:
    """Schedule ``extract_and_persist`` as a tracked ``asyncio.Task`` without blocking."""
    task = asyncio.create_task(
        extract_and_persist(
            customer_id=customer_id,
            customer_message=customer_message,
            working_facts=working_facts,
            profile_store=profile_store,
            llm_extract_fn=llm_extract_fn,
        ),
        name=f"extract-facts-{customer_id}",
    )
    _PENDING_TASKS.add(task)
    task.add_done_callback(_PENDING_TASKS.discard)
    return task


async def flush_pending_extractions() -> None:
    """Await all currently tracked background extraction tasks (for tests & clean shutdown)."""
    if not _PENDING_TASKS:
        return
    snapshot = list(_PENDING_TASKS)
    await asyncio.gather(*snapshot, return_exceptions=True)
