"""Deterministic greeting & small-talk guard preventing premature diagnosis.

Ensures pure greetings or pleasantries with no stated broadband intent (e.g.
``"hi"``, ``"hello"``, ``"hey"``, ``"good morning"``) trigger **zero** tool or
specialist calls and skip the async durable-fact extractor.
"""

from __future__ import annotations

import re
from typing import Any

_METADATA_HEADER_RE = re.compile(
    r"^\s*(?:\[(?:Customer metadata|Active session state):[^\]]*\]\s*)+",
    re.IGNORECASE,
)
_NON_WORD_RE = re.compile(r"[^a-z0-9\s]+")
_MULTI_SPACE_RE = re.compile(r"\s+")

_PURE_GREETING_PHRASES: frozenset[str] = frozenset(
    {
        "hi",
        "hello",
        "hey",
        "hiya",
        "howdy",
        "yo",
        "greetings",
        "hi there",
        "hello there",
        "hey there",
        "hiya there",
        "good morning",
        "good afternoon",
        "good evening",
        "morning",
        "afternoon",
        "evening",
        "hi good morning",
        "hello good morning",
        "hey good morning",
        "hi good afternoon",
        "hello good afternoon",
        "hi good evening",
        "hello good evening",
        "how are you",
        "how are you doing",
        "how are things",
        "hi how are you",
        "hello how are you",
        "hey how are you",
        "hi how are you doing",
        "hello how are you doing",
        "hi guardian",
        "hello guardian",
        "hey guardian",
        "hi team",
        "hello team",
        "hey team",
        "anyone there",
        "are you there",
        "hello anyone there",
    }
)


def strip_customer_metadata_prefix(text: str) -> str:
    """Remove any leading ``[Customer metadata: ...]`` wrapper from a prompt."""
    if not text:
        return ""
    return _METADATA_HEADER_RE.sub("", text).strip()


def is_pure_greeting(message: str) -> bool:
    """Return True if ``message`` is only a greeting/small-talk with no intent."""
    body = strip_customer_metadata_prefix(message)
    if not body:
        return False
    cleaned = _NON_WORD_RE.sub(" ", body.lower())
    normalized = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    if not normalized:
        return False
    return normalized in _PURE_GREETING_PHRASES


def _latest_user_text_from_request(llm_request: Any) -> str:
    contents = getattr(llm_request, "contents", None) or []
    if not contents:
        return ""
    last = contents[-1]
    if getattr(last, "role", None) != "user":
        return ""
    parts = getattr(last, "parts", None) or []
    texts = [p.text for p in parts if getattr(p, "text", None)]
    return "\n".join(texts).strip()


def greeting_guard_before_model(
    callback_context: Any,
    llm_request: Any,
) -> Any:
    """ADK ``before_model_callback`` disabling all tools on pure greeting turns."""
    state = getattr(callback_context, "state", None)
    user_text = _latest_user_text_from_request(llm_request)
    if not user_text and isinstance(state, dict):
        user_text = str(state.get("latest_user_message") or "")

    if is_pure_greeting(user_text):
        if isinstance(state, dict):
            state["greeting_only_turn"] = True
        if getattr(llm_request, "config", None) is not None:
            llm_request.config.tools = None
        tools_dict = getattr(llm_request, "tools_dict", None)
        if isinstance(tools_dict, dict):
            tools_dict.clear()
    elif isinstance(state, dict):
        state["greeting_only_turn"] = False

    return None
