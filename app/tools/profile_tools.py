"""Bounded customer profile and synchronous working-context memory tools.

Every tool validates inputs/outputs through ``app.tools.schemas`` Pydantic
models, scrubs PII via ``app.plugins.redaction.scrub_text`` before storing,
and returns guided ``recovery_hint`` payloads instead of raising exceptions.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from google.adk.tools import ToolContext
from pydantic import ValidationError

from app.memory.profile_store import get_profile_store
from app.memory.working_context import (
    is_session_fault_resolved,
    merge_context_facts,
    read_working_facts,
    validate_and_coerce_fact,
    write_working_fact,
)
from app.tools.schemas import (
    FACT_VOCABULARY,
    ContextFactItem,
    CustomerContext,
    FactRecordResult,
    GetCustomerContextInput,
    RecordContextFactInput,
)

logger = logging.getLogger(__name__)


def _days_until_contract_end(contract_end_date: str, reference_iso: str) -> int:
    ref_dt = dt.datetime.fromisoformat(reference_iso.replace("Z", "+00:00"))
    end_date = dt.date.fromisoformat(contract_end_date)
    return (end_date - ref_dt.date()).days


def get_customer_context(
    customer_id: str,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Retrieve merged durable profile and current-session working context for a customer.

    Combines durable facts persisted in ``profile_store`` with session-scoped
    facts recorded synchronously via ``record_context_fact`` in ADK session
    state, with **session facts winning on key conflict**. Also returns current
    plan metadata, ``days_until_contract_end`` (computed relative to dataset
    ``generated_at``, never wall-clock time), ``open_fault`` status,
    ``marketing_consent``, ``requested_offer_ids``, and derived flags such as
    ``already_on_top_tier``. Never returns raw ``contact_phone`` or
    ``contact_email`` to the LLM.

    Args:
        customer_id: Customer account identifier (format ``NC-100001`` to ``NC-100050``).
        tool_context: Optional ADK ``ToolContext`` injected automatically at runtime.

    Returns:
        A validated ``CustomerContext`` dictionary containing ``status``
        (``"ok"`` | ``"not_found"`` | ``"error"``), ``customer_id``,
        ``display_name``, ``postcode_area``, ``plan``, ``contract_end_date``,
        ``days_until_contract_end``, ``open_fault``, ``marketing_consent``,
        ``derived_flags``, ``requested_offer_ids``, ``facts`` (list of
        ``ContextFactItem`` with ``source_layer``), and ``recovery_hint``.
    """
    try:
        validated = GetCustomerContextInput(customer_id=customer_id)
        norm_cust = validated.customer_id.strip().upper()
    except ValidationError:
        return CustomerContext(
            status="not_found",
            customer_id=str(customer_id),
            recovery_hint=(
                "Provide a valid customer_id (format NC-100001 to NC-100050) "
                "to retrieve customer context."
            ),
        ).model_dump()

    try:
        store = get_profile_store()
        customer = store.get_customer(norm_cust)
    except Exception:
        logger.exception("Failed loading customer profile in get_customer_context.")
        return CustomerContext(
            status="error",
            customer_id=norm_cust,
            recovery_hint=(
                "Customer profile store is temporarily unavailable. Proceed "
                "without stored profile facts and inform the operator."
            ),
        ).model_dump()

    if customer is None:
        return CustomerContext(
            status="not_found",
            customer_id=norm_cust,
            recovery_hint=(
                f"Customer '{norm_cust}' was not found. Ask the customer to "
                "confirm their account ID (format NC-100001 to NC-100050)."
            ),
        ).model_dump()

    session_state = tool_context.state if tool_context is not None else None
    session_facts = read_working_facts(session_state, norm_cust)
    merged_raw = merge_context_facts(customer.get("context_facts", []), session_facts)
    fact_items = [ContextFactItem.model_validate(item) for item in merged_raw]

    open_fault = customer.get("open_fault")
    if is_session_fault_resolved(session_state, norm_cust):
        open_fault = None

    plan = customer["plan"]
    derived_flags = {"already_on_top_tier": int(plan.get("tier_rank", 0)) == 4}
    ref_iso = str(customer.get("generated_at", "2026-12-21T06:00:00Z"))
    days_left = _days_until_contract_end(customer["contract_end_date"], ref_iso)

    return CustomerContext(
        status="ok",
        customer_id=norm_cust,
        display_name=customer["display_name"],
        postcode_area=customer["postcode_area"],
        plan=plan,
        contract_end_date=customer["contract_end_date"],
        days_until_contract_end=days_left,
        open_fault=open_fault,
        marketing_consent=bool(customer.get("marketing_consent", True)),
        derived_flags=derived_flags,
        requested_offer_ids=list(customer.get("requested_offer_ids", [])),
        facts=fact_items,
    ).model_dump()


def record_context_fact(
    customer_id: str,
    fact_key: str,
    fact_value: str,
    source_quote: str,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Synchronously record a validated, PII-scrubbed usage fact into session working context.

    Validates ``fact_key`` against the closed 10-key vocabulary and parses
    ``fact_value`` (``"true"``/``"false"`` for booleans, or exact allowed enum
    strings for ``property_size`` and ``dead_zones``). Scrubs PII from
    ``source_quote`` via ``redaction.scrub_text`` **before** storing so phone
    numbers, emails, full postcodes, and account IDs never enter working
    context or logs. Writes synchronously to ADK session state so the fact is
    immediately visible later in the same turn; durable persistence happens
    asynchronously after the turn completes via ``app.memory.extractor``.

    Args:
        customer_id: Customer account identifier (format ``NC-100001`` to ``NC-100050``).
        fact_key: One of ``works_from_home``, ``heavy_evening_use``,
            ``multiple_users``, ``has_children``, ``gaming_household``,
            ``streaming_heavy``, ``runs_business``, ``smart_home``,
            ``property_size``, or ``dead_zones``.
        fact_value: String representation of the value: ``"true"`` or ``"false"``
            for boolean keys; ``"flat"``, ``"small_house"``, or ``"large_house"``
            for ``property_size``; ``"none"``, ``"one_room"``, or
            ``"multiple_rooms"`` for ``dead_zones``.
        source_quote: Short verbatim customer quote supporting the fact (PII
            scrubbed automatically before storage).
        tool_context: Optional ADK ``ToolContext`` injected automatically at runtime.

    Returns:
        A validated ``FactRecordResult`` dictionary containing ``status``
        (``"recorded"`` | ``"rejected"`` | ``"not_found"`` | ``"error"``),
        ``customer_id``, ``fact`` (validated ``ContextFactItem`` with
        ``source_layer="session"``), and ``recovery_hint`` on rejection/error.
    """
    try:
        validated = RecordContextFactInput(
            customer_id=customer_id,
            fact_key=fact_key,
            fact_value=fact_value,
            source_quote=source_quote,
        )
        norm_cust = validated.customer_id.strip().upper()
    except ValidationError:
        valid_keys = ", ".join(sorted(FACT_VOCABULARY.keys()))
        return FactRecordResult(
            status="rejected",
            customer_id=str(customer_id),
            recovery_hint=(
                "Provide non-empty customer_id, fact_key, fact_value, and "
                f"source_quote. Allowed fact_keys: {valid_keys}."
            ),
        ).model_dump()

    ok, canonical_val, err_hint = validate_and_coerce_fact(
        validated.fact_key, validated.fact_value
    )
    if not ok:
        return FactRecordResult(
            status="rejected",
            customer_id=norm_cust,
            recovery_hint=err_hint,
        ).model_dump()

    try:
        if get_profile_store().get_customer(norm_cust) is None:
            return FactRecordResult(
                status="not_found",
                customer_id=norm_cust,
                recovery_hint=(
                    f"Customer '{norm_cust}' was not found. Confirm the account ID "
                    "(format NC-100001 to NC-100050) before recording facts."
                ),
            ).model_dump()
    except Exception:
        logger.exception("Failed checking customer existence in record_context_fact.")
        return FactRecordResult(
            status="error",
            customer_id=norm_cust,
            recovery_hint="Profile store unavailable; continue without recording fact.",
        ).model_dump()

    state = tool_context.state if tool_context is not None else {}
    entry = write_working_fact(
        state,
        customer_id=norm_cust,
        fact_key=validated.fact_key,
        value=canonical_val,
        source_quote=validated.source_quote,
        confidence=0.95,
    )
    return FactRecordResult(
        status="recorded",
        customer_id=norm_cust,
        fact=ContextFactItem.model_validate(entry),
    ).model_dump()
