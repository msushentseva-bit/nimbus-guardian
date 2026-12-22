"""Deterministic Service-State Gate blocking `offers_agent` in code.

Enforces ``PROTECTION MODE`` vs ``COMMERCIAL MODE`` via both:
1. ``before_tool_callback`` on the coordinator intercepting ``offers_agent`` calls.
2. ``before_agent_callback`` on ``offers_agent`` itself (defense in depth).

Blocks ``offers_agent`` whenever ANY of four conditions hold:
- Customer has an unresolved ``open_fault`` on their account.
- A fault/outage was raised in the current session (and not yet resolved).
- Customer's message exhibits frustration (deterministic signal detector).
- Customer has ``marketing_consent == False`` (``reason="no_marketing_consent"``).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Literal

from google.genai import types

from app.memory.profile_store import get_profile_store
from app.memory.working_context import is_session_fault_resolved
from app.plugins.greeting_guard import is_pure_greeting
from app.plugins.sentiment import score_sentiment

logger = logging.getLogger(__name__)

_CUST_ID_RE = re.compile(r"\b(NC-\d{6})\b", re.IGNORECASE)

_FRUSTRATION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(furious|livid|fed up|sick of|disgusted|appalling|unacceptable|not acceptable|ridiculous)\b",
        re.I,
    ),
    re.compile(
        r"\b(useless|terrible|horrible|awful|rubbish|pathetic|joke|nightmare|worst|disappointed)\b",
        re.I,
    ),
    re.compile(
        r"\b(cancel my|cancelling|switching provider|switch provider|leaving nimbus|ombudsman)\b",
        re.I,
    ),
    re.compile(
        r"\b(speak to a manager|want a manager|manager|formal complaint|complaint|complain|escalate this|demand a refund|refund)\b",
        re.I,
    ),
    re.compile(
        r"\b(third time|fourth time|three times|complained|again and again|every single day|wasting my time|waste of time|waiting ages|had enough|just book me)\b",
        re.I,
    ),
    re.compile(
        r"\b(frustrated|frustrating|angry|annoyed|annoying|fuming|not happy|unhappy|for goodness sake|ugh)\b",
        re.I,
    ),
)

_BLOCKED_RECOVERY_HINT = (
    "Do not mention offers or ask a gap-filling question. Focus on resolving "
    "or acknowledging the issue."
)


@dataclass(frozen=True)
class ServiceStateDecision:
    """Deterministic gate outcome for ``offers_agent`` eligibility."""

    allowed: bool
    mode: Literal["COMMERCIAL MODE", "PROTECTION MODE"]
    reason_code: str | None = None
    reason_detail: str | None = None


def detect_frustration(message: str) -> tuple[bool, str | None]:
    """Deterministically detect customer frustration signals in a message."""
    if not message:
        return False, None
    for pattern in _FRUSTRATION_PATTERNS:
        match = pattern.search(message)
        if match:
            return True, f"Frustration signal detected ('{match.group(0)}')"
    return False, None


def evaluate_service_state_gate(
    customer_id: str | None,
    session_state: dict[str, Any] | None = None,
    user_message: str = "",
) -> ServiceStateDecision:
    """Evaluate all four hard policy rules governing ``offers_agent`` access."""
    state = session_state or {}

    # 1. Check customer record (open_fault & marketing_consent)
    if customer_id:
        customer = get_profile_store().get_customer(customer_id)
        if customer is not None:
            open_fault = customer.get("open_fault")
            if open_fault is not None and not is_session_fault_resolved(
                state, customer_id
            ):
                fault_code = open_fault.get("fault_code", "UNKNOWN_FAULT")
                return ServiceStateDecision(
                    allowed=False,
                    mode="PROTECTION MODE",
                    reason_code="open_fault",
                    reason_detail=f"Open fault on account: {fault_code}",
                )

            if customer.get("marketing_consent") is False:
                return ServiceStateDecision(
                    allowed=False,
                    mode="PROTECTION MODE",
                    reason_code="no_marketing_consent",
                    reason_detail="Customer has opted out of marketing consent.",
                )

    # 2. Check session-level fault/outage raised in current conversation
    if state.get("session_fault_raised") is True and not (
        customer_id and is_session_fault_resolved(state, customer_id)
    ):
        return ServiceStateDecision(
            allowed=False,
            mode="PROTECTION MODE",
            reason_code="session_fault_raised",
            reason_detail="A fault or outage was raised in the current session.",
        )

    # 3. Check active/current Frustrated (-2) state (not an earlier -1 Concerned turn
    # once the fault is resolved and the customer is now Relieved/Positive).
    frustrated, signal_detail = detect_frustration(user_message)
    sent_hist = state.get("sentiment_history")
    active_hist_frustrated = False
    if isinstance(sent_hist, list) and sent_hist:
        latest_pt = sent_hist[-1]
        if int(latest_pt.get("score", 0)) == -2:
            if not user_message:
                active_hist_frustrated = True
            else:
                res = score_sentiment(user_message, prior_history=sent_hist[:-1])
                active_hist_frustrated = res.score == -2

    if frustrated or state.get("customer_frustrated") is True or active_hist_frustrated:
        return ServiceStateDecision(
            allowed=False,
            mode="PROTECTION MODE",
            reason_code="customer_frustration",
            reason_detail=signal_detail or "Customer expressed frustration in session.",
        )

    return ServiceStateDecision(
        allowed=True,
        mode="COMMERCIAL MODE",
        reason_code=None,
        reason_detail="Service state clear and marketing consent active.",
    )


def _extract_customer_id(
    state: dict[str, Any], args: dict[str, Any] | None = None
) -> str | None:
    if state.get("active_customer_id"):
        return str(state["active_customer_id"]).strip().upper()
    if args:
        if args.get("customer_id"):
            return str(args["customer_id"]).strip().upper()
        req = str(args.get("request", ""))
        match = _CUST_ID_RE.search(req)
        if match:
            return match.group(1).upper()
    return None


def service_state_gate_before_tool(
    tool: Any,
    args: dict[str, Any],
    tool_context: Any,
) -> dict[str, Any] | None:
    """ADK ``before_tool_callback`` enforcing greeting guard + ``offers_agent`` gate."""
    tool_name = getattr(tool, "name", "")
    state = getattr(tool_context, "state", {}) or {}
    latest_msg = str(state.get("latest_user_message") or "")

    # Deterministic greeting guard (defense in depth alongside before_model_callback)
    if state.get("greeting_only_turn") is True or is_pure_greeting(latest_msg):
        return {
            "status": "blocked_greeting_only",
            "recovery_hint": (
                "The customer only sent a greeting with no stated issue or request. "
                "Do not call any tools or specialists. Reply warmly in 1 short "
                "sentence greeting them by first name and asking how you can help."
            ),
        }

    if tool_name != "offers_agent":
        return None

    customer_id = _extract_customer_id(state, args)
    user_msg = str(latest_msg or args.get("request") or "")

    decision = evaluate_service_state_gate(
        customer_id=customer_id,
        session_state=state,
        user_message=user_msg,
    )
    if decision.allowed:
        return None

    logger.warning(
        json.dumps(
            {
                "event": "service_state_gate_blocked",
                "tool_name": tool_name,
                "mode": decision.mode,
                "reason": decision.reason_code,
                "detail": decision.reason_detail,
            }
        )
    )
    return {
        "status": "blocked_by_policy",
        "mode": decision.mode,
        "reason": decision.reason_code,
        "detail": decision.reason_detail,
        "recovery_hint": _BLOCKED_RECOVERY_HINT,
    }


def service_state_gate_before_agent(callback_context: Any) -> types.Content | None:
    """ADK ``before_agent_callback`` on ``offers_agent`` (defense in depth)."""
    state = getattr(callback_context, "state", {}) or {}
    customer_id = _extract_customer_id(state)
    user_msg = str(state.get("latest_user_message") or "")

    decision = evaluate_service_state_gate(
        customer_id=customer_id,
        session_state=state,
        user_message=user_msg,
    )
    if decision.allowed:
        return None

    logger.warning(
        json.dumps(
            {
                "event": "service_state_gate_blocked",
                "agent_name": "offers_agent",
                "mode": decision.mode,
                "reason": decision.reason_code,
                "detail": decision.reason_detail,
            }
        )
    )
    payload = json.dumps(
        {
            "status": "blocked_by_policy",
            "mode": decision.mode,
            "reason": decision.reason_code,
            "detail": decision.reason_detail,
            "recovery_hint": _BLOCKED_RECOVERY_HINT,
        }
    )
    return types.Content(role="model", parts=[types.Part.from_text(text=payload)])
