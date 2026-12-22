"""Conversation history compaction: ADK ``EventsCompactionConfig`` + deterministic helper.

Wires ADK's built-in ``EventsCompactionConfig`` onto ``App`` using thresholds from
``app.config``, and provides a pure, deterministic token-estimation and sliding-window
compaction helper so long-conversation compaction (Scenario 19) is verifiable both
offline in CI and live at runtime.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from google.adk.apps.app import EventsCompactionConfig

from app.config import (
    COMPACTION_INTERVAL_TURNS,
    COMPACTION_OVERLAP_SIZE,
    COMPACTION_TOKEN_THRESHOLD,
    get_config,
)


def build_events_compaction_config() -> EventsCompactionConfig:
    """Build ADK ``EventsCompactionConfig`` from ``app.config`` thresholds."""
    cfg = get_config()
    return EventsCompactionConfig(
        compaction_interval=cfg.compaction_interval_turns,
        overlap_size=cfg.compaction_overlap_size,
        token_threshold=cfg.compaction_token_threshold,
        event_retention_size=max(2, cfg.compaction_overlap_size + 1),
    )


def estimate_tokens(text: str) -> int:
    """Deterministic lightweight token estimator (~4 chars per token)."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4.0))


def estimate_history_tokens(turns: list[dict[str, Any]]) -> int:
    """Estimate total token count across a list of ``{"role": ..., "text": ...}`` turns."""
    return sum(estimate_tokens(str(t.get("text", ""))) + 4 for t in turns)


@dataclass(frozen=True)
class CompactionResult:
    """Outcome of running deterministic sliding-window + summary compaction."""

    compacted: bool
    original_turn_count: int
    retained_turn_count: int
    original_tokens: int
    compacted_tokens: int
    summary: str
    preserved_facts: list[str] = field(default_factory=list)
    retained_turns: list[dict[str, Any]] = field(default_factory=list)


def compact_conversation_history(
    turns: list[dict[str, Any]],
    *,
    known_facts: list[str] | None = None,
    token_threshold: int = COMPACTION_TOKEN_THRESHOLD,
    interval_turns: int = COMPACTION_INTERVAL_TURNS,
    overlap_size: int = COMPACTION_OVERLAP_SIZE,
) -> CompactionResult:
    """Compact older turns into a dense summary when turn or token thresholds fire.

    Retains the most recent ``max(2, overlap_size + 1)`` turns verbatim while
    preserving key customer facts, fault codes, and tool ETAs in ``summary``.
    """
    orig_tokens = estimate_history_tokens(turns)
    n_turns = len(turns)
    should_compact = n_turns >= interval_turns or orig_tokens >= token_threshold

    if not should_compact or n_turns <= max(2, overlap_size + 1):
        return CompactionResult(
            compacted=False,
            original_turn_count=n_turns,
            retained_turn_count=n_turns,
            original_tokens=orig_tokens,
            compacted_tokens=orig_tokens,
            summary="",
            preserved_facts=list(known_facts or []),
            retained_turns=list(turns),
        )

    keep_count = max(2, overlap_size + 1)
    older = turns[:-keep_count]
    recent = turns[-keep_count:]

    # Extract concise highlights from older turns + preserved durable facts
    highlights: list[str] = []
    for item in older:
        role = str(item.get("role", "user"))
        snippet = str(item.get("text", "")).strip().replace("\n", " ")[:100]
        if snippet:
            highlights.append(f"{role}: {snippet}")

    facts_list = list(known_facts or [])
    summary_parts = [f"Compacted {len(older)} earlier turns."]
    if facts_list:
        summary_parts.append("Preserved facts: " + ", ".join(facts_list) + ".")
    if highlights:
        summary_parts.append("Key earlier excerpts: " + " | ".join(highlights[:4]))

    summary = " ".join(summary_parts)
    retained = [{"role": "system", "text": summary}, *recent]
    compacted_tokens = estimate_history_tokens(retained)

    return CompactionResult(
        compacted=True,
        original_turn_count=n_turns,
        retained_turn_count=len(retained),
        original_tokens=orig_tokens,
        compacted_tokens=compacted_tokens,
        summary=summary,
        preserved_facts=facts_list,
        retained_turns=retained,
    )
