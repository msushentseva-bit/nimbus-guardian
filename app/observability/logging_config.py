"""Structured JSON logging and paired ``tool_intent`` / ``tool_outcome`` ADK plugin.

Never uses ``print()``. Every JSON record includes ``timestamp``, ``level``,
``event``, ``session_id``, ``customer_id_hash`` (HMAC-SHA256 using
``LOG_HASH_SALT``, never raw PII), ``agent_name``, and ``tool_name`` (when
applicable). Every tool call emits two paired records linked by a shared UUID
``tool_invocation_id``:
1. ``event="tool_intent"`` in ``before_tool_callback``
2. ``event="tool_outcome"`` in ``after_tool_callback``
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import json
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from google.adk.plugins import BasePlugin

from app.config import resolve_log_hash_salt
from app.plugins.redaction import scrub_value

logger = logging.getLogger("nimbus_guardian.audit")

# ContextVar binding the browser's root session_id so inner AgentTool sub-agent
# tool calls (support_agent / offers_agent) route back to the browser's SSE stream.
ACTIVE_UI_SESSION_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "active_ui_session_id", default=""
)

# Live per-session queues receiving real-time tool start/finish events for UI SSE
_SESSION_TOOL_QUEUES: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}


def bind_ui_session_id(session_id: str) -> contextvars.Token[str]:
    """Bind ``session_id`` into the current async context so child AgentTool tasks inherit it."""
    return ACTIVE_UI_SESSION_ID.set(session_id)


def reset_ui_session_id(token: contextvars.Token[str]) -> None:
    """Restore previous ``ACTIVE_UI_SESSION_ID`` context token."""
    ACTIVE_UI_SESSION_ID.reset(token)


def register_session_tool_queue(
    session_id: str, queue: asyncio.Queue[dict[str, Any]]
) -> None:
    """Register an asyncio.Queue to receive live tool start/finish events for ``session_id``."""
    _SESSION_TOOL_QUEUES.setdefault(session_id, set()).add(queue)


def unregister_session_tool_queue(
    session_id: str, queue: asyncio.Queue[dict[str, Any]]
) -> None:
    """Unregister a previously registered tool event queue."""
    queues = _SESSION_TOOL_QUEUES.get(session_id)
    if not queues:
        return
    queues.discard(queue)
    if not queues:
        _SESSION_TOOL_QUEUES.pop(session_id, None)


def _notify_session_queues(session_id: str, event_payload: dict[str, Any]) -> None:
    if not session_id:
        return
    for q in list(_SESSION_TOOL_QUEUES.get(session_id, ())):
        try:
            q.put_nowait(event_payload)
        except Exception:
            logger.debug("Could not push live tool event to UI queue.", exc_info=True)


_FAILURE_STATUSES: frozenset[str] = frozenset(
    {
        "error",
        "blocked_by_policy",
        "blocked_unsafe",
        "prerequisites_not_met",
        "rejected",
        "not_eligible",
        "not_found",
        "invalid_slot",
        "invalid_option",
        "invalid_input",
    }
)


def hash_customer_id(customer_id: str | None) -> str:
    """Return a non-reversible HMAC-SHA256 digest of ``customer_id`` for logs."""
    if not customer_id:
        return ""
    salt = resolve_log_hash_salt().encode("utf-8")
    digest = hmac.new(
        salt, customer_id.strip().upper().encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return digest[:16]


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line structured JSON with mandatory fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "event": getattr(record, "event", record.getMessage()),
            "session_id": getattr(record, "session_id", ""),
            "customer_id_hash": getattr(record, "customer_id_hash", ""),
            "agent_name": getattr(record, "agent_name", ""),
            "tool_name": getattr(record, "tool_name", ""),
        }
        extra_fields = getattr(record, "extra_fields", None)
        if isinstance(extra_fields, dict):
            payload.update(scrub_value(extra_fields))
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_structured_logging(level: int = logging.INFO) -> logging.Logger:
    """Attach ``JsonLogFormatter`` to the ``nimbus_guardian`` root logger."""
    root = logging.getLogger("nimbus_guardian")
    root.setLevel(level)
    if not any(
        isinstance(getattr(h, "formatter", None), JsonLogFormatter)
        for h in root.handlers
    ):
        handler = logging.StreamHandler()
        handler.setFormatter(JsonLogFormatter())
        root.addHandler(handler)
    return root


def emit_structured_event(
    event: str,
    *,
    level: int = logging.INFO,
    session_id: str = "",
    customer_id: str | None = None,
    agent_name: str = "",
    tool_name: str = "",
    **fields: Any,
) -> dict[str, Any]:
    """Emit a PII-scrubbed structured JSON log record and return its dict payload."""
    cust_hash = hash_customer_id(customer_id)
    scrubbed_fields = scrub_value(fields)
    record_payload: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "level": logging.getLevelName(level),
        "event": event,
        "session_id": session_id,
        "customer_id_hash": cust_hash,
        "agent_name": agent_name,
        "tool_name": tool_name,
        **scrubbed_fields,
    }
    logger.log(
        level,
        event,
        extra={
            "event": event,
            "session_id": session_id,
            "customer_id_hash": cust_hash,
            "agent_name": agent_name,
            "tool_name": tool_name,
            "extra_fields": scrubbed_fields,
        },
    )
    return record_payload


class ObservabilityPlugin(BasePlugin):
    """ADK ``BasePlugin`` emitting paired ``tool_intent`` and ``tool_outcome`` logs."""

    def __init__(self, name: str = "nimbus_observability") -> None:
        super().__init__(name=name)
        self._inflight: dict[str, tuple[str, float]] = {}

    @staticmethod
    def _invocation_key(tool: Any, tool_context: Any) -> str:
        fc_id = getattr(tool_context, "function_call_id", None)
        if fc_id:
            return str(fc_id)
        return f"{getattr(tool, 'name', 'tool')}:{id(tool_context)}"

    async def before_tool_callback(
        self,
        *,
        tool: Any,
        tool_args: dict[str, Any],
        tool_context: Any,
    ) -> dict[str, Any] | None:
        inv_id = str(uuid.uuid4())
        key = self._invocation_key(tool, tool_context)
        self._inflight[key] = (inv_id, time.monotonic())

        state = getattr(tool_context, "state", {}) or {}
        customer_id = state.get("active_customer_id") or tool_args.get("customer_id")
        session_id = str(getattr(getattr(tool_context, "session", None), "id", ""))
        agent_name = str(getattr(tool_context, "agent_name", ""))

        tool_name = str(getattr(tool, "name", ""))
        ui_sid = ACTIVE_UI_SESSION_ID.get() or session_id
        _notify_session_queues(
            ui_sid,
            {
                "phase": "start",
                "tool_name": tool_name,
                "queried_at": datetime.now(UTC).strftime("%H:%M"),
            },
        )
        emit_structured_event(
            "tool_intent",
            session_id=session_id,
            customer_id=str(customer_id) if customer_id else None,
            agent_name=agent_name,
            tool_name=tool_name,
            tool_invocation_id=inv_id,
            args=scrub_value(tool_args),
        )
        return None

    async def after_tool_callback(
        self,
        *,
        tool: Any,
        tool_args: dict[str, Any],
        tool_context: Any,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        key = self._invocation_key(tool, tool_context)
        inv_id, started = self._inflight.pop(key, (str(uuid.uuid4()), time.monotonic()))
        duration_ms = round((time.monotonic() - started) * 1000.0, 2)

        state = getattr(tool_context, "state", {}) or {}
        customer_id = state.get("active_customer_id") or tool_args.get("customer_id")
        session_id = str(getattr(getattr(tool_context, "session", None), "id", ""))
        agent_name = str(getattr(tool_context, "agent_name", ""))

        status = str(result.get("status", "ok")) if isinstance(result, dict) else "ok"
        success = status not in _FAILURE_STATUSES

        tool_name = str(getattr(tool, "name", ""))
        ui_sid = ACTIVE_UI_SESSION_ID.get() or session_id
        _notify_session_queues(
            ui_sid,
            {
                "phase": "finish",
                "tool_name": tool_name,
                "queried_at": datetime.now(UTC).strftime("%H:%M"),
                "result": result if isinstance(result, dict) else {},
            },
        )
        emit_structured_event(
            "tool_outcome",
            session_id=session_id,
            customer_id=str(customer_id) if customer_id else None,
            agent_name=agent_name,
            tool_name=tool_name,
            tool_invocation_id=inv_id,
            outcome_status=status,
            success=success,
            duration_ms=duration_ms,
        )
        return None
