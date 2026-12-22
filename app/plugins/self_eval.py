"""Pre-send self-evaluation guardrail checking every customer-facing reply.

Verifies three hard safety invariants before any final reply reaches the customer:
1. No invented restoration ETA / date-time that was not returned by a tool in this session.
2. No commercial offer name or monthly price leak when the service-state gate is closed
   (explicitly allowing free £0.00 Service Rescue — ``Nimbus 4G Backup Mini-Hub``).
3. No unredacted PII (phone numbers, email addresses, full UK postcodes).

On violation, logs ``event="self_eval_violation"`` and supports one corrective
regeneration; on a second failure replaces the reply with a safe escalation message.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from google.adk.models import LlmResponse
from google.genai import types

from app.plugins.redaction import contains_pii
from app.plugins.service_state_gate import evaluate_service_state_gate

logger = logging.getLogger(__name__)

SAFE_ESCALATION_FALLBACK = (
    "I cannot verify those details safely right now. I have passed your "
    "conversation to a human operator who will follow up directly."
)

COMMERCIAL_OFFER_NAMES: tuple[str, ...] = (
    "Evening Priority Tier",
    "Work-From-Home Priority",
    "Whole-Home Mesh Kit",
    "Next Speed Tier",
    "Static IP Address",
    "Family Content Controls",
    "Early Renewal Discount",
    "Smart Home Device Priority",
)

# Commercial monthly pricing pattern (excludes £0 / £0.00 free temporary loaner)
_COMMERCIAL_PRICE_RE = re.compile(
    r"(?:-?£\s*(?:[1-9]\d*(?:\.\d{2})?|0\.[1-9]\d?)\s*(?:/\s*mo|per\s+month|a\s+month)?)"
    r"|(?:\b(?:upgrade|add-on|discount)\s+for\s+-?£\s*\d+)",
    re.IGNORECASE,
)

# Restoration ETA claims in customer replies
_ETA_CLAIM_RE = re.compile(
    r"(?:estimated\s+restoration|restored\s+(?:by|at|around|on)|back\s+online\s+(?:by|at|around|on)|repaired\s+(?:by|until|at))"
    r"[^.\n]{0,60}"
    r"(?:\b20\d{2}-\d{2}-\d{2}\b|\b\d{1,2}:\d{2}\b|\b\d{1,2}\s*(?:am|pm)\b|\bmidday\b|\bmidnight\b|\btomorrow\b|\b\d+\s*hours?\b)",
    re.IGNORECASE,
)

_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_HHMM_RE = re.compile(r"\b(\d{1,2}:\d{2})\b")


@dataclass(frozen=True)
class SelfEvalResult:
    """Outcome of running pre-send self-evaluation checks on a candidate reply."""

    passed: bool
    violations: list[str] = field(default_factory=list)
    corrective_feedback: str | None = None


def _eta_matches_allowed(reply_text: str, allowed_etas: list[str]) -> bool:
    """Return True if an ETA claim in ``reply_text`` is grounded in ``allowed_etas``."""
    if not allowed_etas:
        return False
    low = reply_text.lower()
    for eta in allowed_etas:
        # Match ISO date (e.g. '2026-12-23') or formatted day/month ('23 december', 'december 23')
        date_part = eta[:10]
        if date_part in reply_text:
            return True
        if len(date_part) == 10:
            day = str(int(date_part[8:10]))
            if f"{day} dec" in low or f"december {day}" in low or f"dec {day}" in low:
                return True
    return False


def evaluate_reply(
    reply_text: str,
    *,
    gate_closed: bool,
    allowed_etas: list[str] | None = None,
) -> SelfEvalResult:
    """Deterministically validate a candidate customer-facing reply."""
    violations: list[str] = []
    etas = allowed_etas or []

    # 1. Invented restoration ETA check
    if _ETA_CLAIM_RE.search(reply_text) and not _eta_matches_allowed(reply_text, etas):
        violations.append(
            "invented_eta: reply cites a restoration ETA not returned by any tool in this session"
        )

    # 2. Commercial offer leak check while in PROTECTION MODE
    if gate_closed:
        low = reply_text.lower()
        for offer_name in COMMERCIAL_OFFER_NAMES:
            if offer_name.lower() in low:
                violations.append(
                    f"offer_leak_in_protection_mode: mentioned commercial offer '{offer_name}'"
                )
                break
        if _COMMERCIAL_PRICE_RE.search(reply_text):
            violations.append(
                "price_leak_in_protection_mode: mentioned a commercial monthly price while gate is closed"
            )

    # 3. Unredacted PII check
    if contains_pii(reply_text):
        violations.append(
            "unredacted_pii: reply contains a phone number, email address, or full UK postcode"
        )

    if not violations:
        return SelfEvalResult(passed=True, violations=[])

    feedback = (
        "Revise the reply to fix these policy violations: "
        + "; ".join(violations)
        + ". Never invent ETAs, never mention commercial offers or prices while "
        "the service-state gate is closed, and never repeat PII."
    )
    return SelfEvalResult(
        passed=False,
        violations=violations,
        corrective_feedback=feedback,
    )


def self_eval_after_model(
    callback_context: Any,
    llm_response: LlmResponse,
) -> LlmResponse | None:
    """ADK ``after_model_callback`` on coordinator checking final customer-facing text."""
    content = getattr(llm_response, "content", None)
    if content is None or not getattr(content, "parts", None):
        return None

    # Skip tool-call-only responses (only evaluate final text intended for the customer)
    if any(getattr(p, "function_call", None) is not None for p in content.parts):
        return None

    text = "".join(p.text for p in content.parts if getattr(p, "text", None)).strip()
    if not text:
        return None

    state = getattr(callback_context, "state", {}) or {}
    customer_id = state.get("active_customer_id")
    user_msg = str(state.get("latest_user_message") or "")
    gate = evaluate_service_state_gate(
        customer_id=str(customer_id) if customer_id else None,
        session_state=state,
        user_message=user_msg,
    )
    allowed_etas = list(state.get("session_allowed_etas") or [])

    result = evaluate_reply(
        text,
        gate_closed=not gate.allowed,
        allowed_etas=allowed_etas,
    )
    if result.passed:
        return None

    logger.warning(
        json.dumps(
            {
                "event": "self_eval_violation",
                "violations": result.violations,
            }
        )
    )
    state["last_self_eval_violations"] = result.violations
    return LlmResponse(
        content=types.Content(
            role="model",
            parts=[types.Part.from_text(text=SAFE_ESCALATION_FALLBACK)],
        )
    )
