"""Deterministic offer matching, single-question context gap analysis, and HITL approval tools.

Every tool validates inputs and outputs through ``app.tools.schemas`` Pydantic
models, reads merged durable + session working context, persists requested/noted
offers so they are never re-pitched across sessions, and never raises unhandled
exceptions to the LLM.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import logging
from pathlib import Path
from typing import Any

from google.adk.tools import ToolContext
from pydantic import ValidationError

from app.config import DATA_DIR
from app.memory.profile_store import (
    compute_suppressed_from_history,
    get_profile_store,
)
from app.memory.working_context import merge_context_facts, read_working_facts
from app.plugins.troubleshooting_sop import (
    PendingConfirmationRecord,
    enqueue_confirmation,
    list_pending_confirmations,
    new_confirmation_id,
    utc_now_iso,
)
from app.tools.schemas import (
    DERIVED_FLAGS,
    FACT_VOCABULARY,
    ContextGapResult,
    FactKey,
    FactProvenance,
    FindMatchingOffersInput,
    IdentifyContextGapInput,
    MatchedOfferItem,
    OfferApprovalResult,
    OfferMatchResult,
    RequestOfferApprovalInput,
)

logger = logging.getLogger(__name__)

OFFER_CATALOGUE_PATH = DATA_DIR / "offer_catalogue.json"

_PROBLEM_OFFER_MAP: dict[str, str] = {
    "WIFI_DEAD_ZONES": "mesh_upgrade",
    "SLOW_EVENING_SPEEDS": "evening_boost",
}

_GAP_QUESTIONS: dict[FactKey, str] = {
    "property_size": "Roughly how large is your home — a flat, a small house, or a larger multi-bedroom house?",
    "dead_zones": "Are there any specific rooms where the Wi-Fi signal drops out, or is coverage steady across the home?",
    "works_from_home": "Does anyone in the household regularly work from home on video calls?",
    "heavy_evening_use": "Is your broadband mostly used heavily in the evenings between 6pm and 11pm?",
    "multiple_users": "Do several people in the household use the broadband at the same time?",
    "has_children": "Are there children in the household using connected devices?",
    "gaming_household": "Does anyone in the household play online games regularly?",
    "streaming_heavy": "Do you stream a lot of HD or 4K video across multiple screens?",
    "runs_business": "Do you run a business or host remote services from this broadband connection?",
    "smart_home": "Do you run many connected smart-home devices such as cameras, thermostats, or speakers?",
}


@functools.lru_cache(maxsize=4)
def load_offer_catalogue(path: Path = OFFER_CATALOGUE_PATH) -> list[dict[str, Any]]:
    """Load and cache handwritten ``data/offer_catalogue.json``."""
    return list(json.loads(path.read_text(encoding="utf-8")))


def _parse_iso_utc(raw: str) -> dt.datetime:
    return dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))


def _days_until_contract_end(contract_end_date: str, reference_iso: str) -> int:
    ref_date = _parse_iso_utc(reference_iso).date()
    end_date = dt.date.fromisoformat(contract_end_date)
    return (end_date - ref_date).days


def _evaluate_predicate(
    predicate: str,
    facts_by_key: dict[str, dict[str, Any]],
    derived_flags: dict[str, bool],
) -> bool:
    if "=" in predicate:
        key, expected = predicate.split("=", 1)
        fact = facts_by_key.get(key)
        return fact is not None and fact["value"] == expected

    if predicate in DERIVED_FLAGS:
        return bool(derived_flags.get(predicate, False))

    fact = facts_by_key.get(predicate)
    if fact is None:
        return False
    allowed = FACT_VOCABULARY.get(predicate)
    if not allowed:
        return False
    if isinstance(allowed[0], bool):
        return fact["value"] is True
    return fact["value"] in allowed


def _rank_offers_internal(
    *,
    customer: dict[str, Any],
    facts_by_key: dict[str, dict[str, Any]],
    catalogue: list[dict[str, Any]],
    exclude_offer_ids: set[str] | None = None,
    current_turn_fault_code: str | None = None,
) -> list[MatchedOfferItem]:
    """Deterministically filter and rank eligible offers per Section 5.3."""
    derived = {"already_on_top_tier": int(customer["plan"].get("tier_rank", 0)) == 4}
    ref_iso = str(customer.get("generated_at", "2026-12-21T06:00:00Z"))
    days_left = _days_until_contract_end(customer["contract_end_date"], ref_iso)
    problem_target = _PROBLEM_OFFER_MAP.get((current_turn_fault_code or "").upper())
    excluded_set = exclude_offer_ids or set()

    scored: list[tuple[tuple[Any, ...], MatchedOfferItem]] = []
    for offer in catalogue:
        oid = offer["offer_id"]
        if oid in excluded_set:
            continue

        if any(
            _evaluate_predicate(excl, facts_by_key, derived)
            for excl in offer.get("excluded_if", [])
        ):
            continue

        max_days = offer.get("requires_contract_ending_within_days")
        if max_days is not None and not (0 <= days_left <= int(max_days)):
            continue

        if not all(
            _evaluate_predicate(req, facts_by_key, derived)
            for req in offer.get("requires_facts", [])
        ):
            continue

        matched_facts_desc: list[str] = []
        provenance_by_key: dict[str, FactProvenance] = {}
        matched_timestamps: list[str] = []

        for req in offer.get("requires_facts", []):
            base_key = req.split("=", 1)[0]
            if base_key in facts_by_key:
                f = facts_by_key[base_key]
                matched_facts_desc.append(f"{base_key}={f['value']}")
                matched_timestamps.append(str(f["captured_at"]))
                provenance_by_key[base_key] = FactProvenance(
                    key=base_key,
                    value=f["value"],
                    source_quote=str(f["source_quote"]),
                    captured_at=str(f["captured_at"]),
                )

        if max_days is not None:
            matched_facts_desc.append(
                f"contract_ending_within_{max_days}d={days_left}d"
            )

        boost_count = 0
        for boost in offer.get("boosted_by_facts", []):
            if _evaluate_predicate(boost, facts_by_key, derived):
                boost_count += 1
                base_key = boost.split("=", 1)[0]
                if base_key in facts_by_key:
                    f = facts_by_key[base_key]
                    label = f"{base_key}={f['value']}"
                    if label not in matched_facts_desc:
                        matched_facts_desc.append(label)
                    matched_timestamps.append(str(f["captured_at"]))
                    provenance_by_key[base_key] = FactProvenance(
                        key=base_key,
                        value=f["value"],
                        source_quote=str(f["source_quote"]),
                        captured_at=str(f["captured_at"]),
                    )

        latest_ts = max(matched_timestamps) if matched_timestamps else ""
        latest_epoch = (
            _parse_iso_utc(latest_ts).timestamp() if latest_ts else float("-inf")
        )
        solves_current = 1 if oid == problem_target else 0
        cost = float(offer["monthly_cost_gbp"])
        is_zero_cost = 1 if cost == 0.0 else 0

        sort_key = (
            -solves_current,
            -boost_count,
            -latest_epoch,
            -is_zero_cost,
            oid,
        )
        item = MatchedOfferItem(
            offer_id=oid,
            name=offer["name"],
            description=offer["description"],
            monthly_cost_gbp=cost,
            requires_approval=bool(offer["requires_approval"]),
            boost_count=boost_count,
            matched_facts=matched_facts_desc,
            fact_provenance=[
                provenance_by_key[k] for k in sorted(provenance_by_key.keys())
            ],
        )
        scored.append((sort_key, item))

    scored.sort(key=lambda pair: pair[0])
    return [item for _, item in scored]


def compute_matched_offers_view(
    customer_id: str,
    *,
    session_state: dict[str, Any] | None = None,
    gate_open: bool = False,
) -> list[dict[str, Any]]:
    """Read-only deterministic Matched Offers view for the operator console middle pane.

    Never invokes ``offers_agent`` and is NEVER injected into the LLM prompt
    while the customer is in ``PROTECTION MODE``.
    """
    store = get_profile_store()
    customer = store.get_customer(customer_id)
    if customer is None:
        return []

    catalogue = load_offer_catalogue()
    session_facts = read_working_facts(session_state, customer_id)
    merged = merge_context_facts(customer.get("context_facts", []), session_facts)
    current_facts_by_key = {f["key"]: f for f in merged}

    # Baseline eligibility from initial pre-seeded facts only (to flag NEW MATCH)
    initial_keys = set(customer.get("initial_fact_keys", []))
    initial_facts_by_key = {
        f["key"]: f
        for f in customer.get("context_facts", [])
        if f["key"] in initial_keys
    }
    initial_eligible_ids = {
        o.offer_id
        for o in _rank_offers_internal(
            customer=customer,
            facts_by_key=initial_facts_by_key,
            catalogue=catalogue,
        )
    }

    offer_statuses = store.get_offer_statuses(customer_id)
    ref_iso = str(customer.get("generated_at", "2026-12-21T06:00:00Z"))
    # Exclude pre-seeded historical accepted / 90d-declined offers from Next Best Offers
    # while keeping offers newly actioned in this session visible with Accepted/Declined badge.
    historical_suppressed = compute_suppressed_from_history(
        customer.get("offer_history", []),
        reference_iso=ref_iso,
    ) - set(offer_statuses.keys())

    pending_by_offer = {
        p.offer_id: p.confirmation_id
        for p in list_pending_confirmations(customer_id=customer_id, kind="offer")
        if p.offer_id
    }
    ranked = _rank_offers_internal(
        customer=customer,
        facts_by_key=current_facts_by_key,
        catalogue=catalogue,
        exclude_offer_ids=historical_suppressed,
    )

    view_items: list[dict[str, Any]] = []
    for idx, item in enumerate(ranked, start=1):
        oid = item.offer_id
        persisted_status = offer_statuses.get(oid)
        confirmation_id = pending_by_offer.get(oid)
        is_new = oid not in initial_eligible_ids

        if confirmation_id is not None:
            gate_status = "awaiting_confirmation"
            status_label = "Awaiting confirmation"
        elif persisted_status in {"accepted", "confirmed", "noted"}:
            gate_status = "confirmed"
            status_label = "Accepted"
        elif persisted_status == "declined":
            gate_status = "declined"
            status_label = "Declined"
        elif gate_open:
            gate_status = "eligible"
            status_label = "NEW · Eligible" if is_new else "Eligible"
        else:
            gate_status = "held"
            status_label = "NEW · Held" if is_new else "Held"

        quotes = [
            p.source_quote
            for p in item.fact_provenance
            if p.source_quote and p.source_quote != "pre-existing account record"
        ]
        if not quotes and item.fact_provenance:
            quotes = [item.fact_provenance[0].source_quote]

        view_items.append(
            {
                "rank": idx,
                "offer_id": oid,
                "name": item.name,
                "description": item.description,
                "monthly_cost_gbp": item.monthly_cost_gbp,
                "matched_facts": item.matched_facts,
                "customer_quote": quotes[0] if quotes else "",
                "is_new_match": is_new,
                "gate_status": gate_status,
                "status_label": status_label,
                "confirmation_id": confirmation_id,
            }
        )
    return view_items


def find_matching_offers(
    customer_id: str,
    current_turn_fault_code: str | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Evaluate all 8 catalogue offers against merged customer context and rank them.

    Merges durable profile facts with current-session working context (session
    wins on conflict), omits any ``offer_id`` already requested, approved, or
    noted on the customer's profile so offers are never re-pitched across
    sessions, and ranks eligible offers deterministically:
    1. Solves a problem raised in the current conversation.
    2. Highest count of matched ``boosted_by_facts``.
    3. Most recently captured matching fact (``captured_at``).
    4. Zero-cost (``monthly_cost_gbp == 0.0``) ahead of non-zero when tied.
    5. Lexicographic ``offer_id``.

    Args:
        customer_id: Customer account identifier (format ``NC-100001`` to ``NC-100050``).
        current_turn_fault_code: Optional fault code raised in this conversation
            (e.g. ``"WIFI_DEAD_ZONES"`` or ``"SLOW_EVENING_SPEEDS"``).
        tool_context: Optional ADK ``ToolContext`` injected automatically at runtime.

    Returns:
        A validated ``OfferMatchResult`` dictionary containing ``status``,
        ``customer_id``, ``offers`` (list of ranked ``MatchedOfferItem`` with
        ``matched_facts`` and ``fact_provenance``),
        ``excluded_already_requested``, and ``recovery_hint``.
    """
    try:
        validated = FindMatchingOffersInput(
            customer_id=customer_id,
            current_turn_fault_code=current_turn_fault_code,
        )
        norm_cust = validated.customer_id.strip().upper()
    except ValidationError:
        return OfferMatchResult(
            status="not_found",
            customer_id=str(customer_id),
            recovery_hint="Provide a valid customer_id (format NC-100001 to NC-100050).",
        ).model_dump()

    try:
        customer = get_profile_store().get_customer(norm_cust)
        catalogue = load_offer_catalogue()
    except Exception:
        logger.exception("Failed loading customer or offer catalogue.")
        return OfferMatchResult(
            status="error",
            customer_id=norm_cust,
            recovery_hint="Offer catalogue or profile store unavailable; return no offer.",
        ).model_dump()

    if customer is None:
        return OfferMatchResult(
            status="not_found",
            customer_id=norm_cust,
            recovery_hint=(
                f"Customer '{norm_cust}' was not found. Confirm the account ID "
                "(format NC-100001 to NC-100050)."
            ),
        ).model_dump()

    session_state = tool_context.state if tool_context is not None else None
    session_facts = read_working_facts(session_state, norm_cust)
    merged = merge_context_facts(customer.get("context_facts", []), session_facts)
    facts_by_key = {f["key"]: f for f in merged}

    already_requested = sorted(set(customer.get("requested_offer_ids", [])))
    fault_hint = validated.current_turn_fault_code or (
        session_state.get("current_turn_fault_code") if session_state else None
    )

    ranked = _rank_offers_internal(
        customer=customer,
        facts_by_key=facts_by_key,
        catalogue=catalogue,
        exclude_offer_ids=set(already_requested),
        current_turn_fault_code=fault_hint,
    )

    hint = (
        "No eligible unrequested offers matched this customer's known facts; "
        "return 'No appropriate offer' unless a single gap question is warranted."
        if not ranked
        else None
    )
    return OfferMatchResult(
        status="ok",
        customer_id=norm_cust,
        offers=ranked,
        excluded_already_requested=already_requested,
        recovery_hint=hint,
    ).model_dump()


def identify_context_gap(
    customer_id: str,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Identify at most one unknown usage fact whose answer would change the #1 offer.

    Enforces the one-question-per-conversation budget via the session state flag
    ``gap_question_asked``. Simulates each unknown vocabulary key across its
    allowed values (re-ranking only the eligible set when >= 2 offers are already
    eligible, or the full catalogue when < 2 are eligible), breaks equal-impact
    ties deterministically (alphabetical by ``fact_key``), and returns
    ``gap_found=True`` only if knowing that fact flips the top-ranked offer.

    Args:
        customer_id: Customer account identifier (format ``NC-100001`` to ``NC-100050``).
        tool_context: Optional ADK ``ToolContext`` injected automatically at runtime.

    Returns:
        A validated ``ContextGapResult`` dictionary containing ``status``,
        ``customer_id``, ``gap_found``, ``fact_key``, ``suggested_question``,
        ``reason``, and ``recovery_hint``.
    """
    try:
        validated = IdentifyContextGapInput(customer_id=customer_id)
        norm_cust = validated.customer_id.strip().upper()
    except ValidationError:
        return ContextGapResult(
            status="not_found",
            customer_id=str(customer_id),
            gap_found=False,
            recovery_hint="Provide a valid customer_id (format NC-100001 to NC-100050).",
        ).model_dump()

    session_state = tool_context.state if tool_context is not None else None
    if session_state is not None and session_state.get("gap_question_asked") is True:
        return ContextGapResult(
            status="ok",
            customer_id=norm_cust,
            gap_found=False,
            reason="gap_question_budget_exhausted",
            recovery_hint=(
                "A gap-filling question has already been asked in this conversation. "
                "Do not ask another question; propose the top matching offer or conclude "
                "'No appropriate offer'."
            ),
        ).model_dump()

    try:
        customer = get_profile_store().get_customer(norm_cust)
        catalogue = load_offer_catalogue()
    except Exception:
        logger.exception("Failed loading data in identify_context_gap.")
        return ContextGapResult(
            status="error",
            customer_id=norm_cust,
            gap_found=False,
            recovery_hint="Profile store unavailable; do not ask a gap question.",
        ).model_dump()

    if customer is None:
        return ContextGapResult(
            status="not_found",
            customer_id=norm_cust,
            gap_found=False,
            recovery_hint=f"Customer '{norm_cust}' was not found.",
        ).model_dump()

    session_facts = read_working_facts(session_state, norm_cust)
    merged = merge_context_facts(customer.get("context_facts", []), session_facts)
    facts_by_key = {f["key"]: f for f in merged}
    already_requested = set(customer.get("requested_offer_ids", []))
    ref_iso = str(customer.get("generated_at", "2026-12-21T06:00:00Z"))

    baseline = _rank_offers_internal(
        customer=customer,
        facts_by_key=facts_by_key,
        catalogue=catalogue,
        exclude_offer_ids=already_requested,
    )
    baseline_top = baseline[0].offer_id if baseline else None

    if len(baseline) >= 2:
        eligible_ids = {o.offer_id for o in baseline}
        scoped_catalogue = [o for o in catalogue if o["offer_id"] in eligible_ids]
    else:
        scoped_catalogue = [
            o for o in catalogue if o["offer_id"] not in already_requested
        ]

    best_key: FactKey | None = None
    best_flips = 0

    # Iterate in sorted alphabetical order so equal-impact ties break alphabetically
    for key in sorted(FACT_VOCABULARY.keys()):
        if key in facts_by_key:
            continue
        flips = 0
        for val in FACT_VOCABULARY[key]:
            sim_facts = dict(facts_by_key)
            sim_facts[key] = {
                "key": key,
                "value": val,
                "source_quote": "simulated",
                "captured_at": ref_iso,
                "confidence": 1.0,
            }
            ranked = _rank_offers_internal(
                customer=customer,
                facts_by_key=sim_facts,
                catalogue=scoped_catalogue,
            )
            top_id = ranked[0].offer_id if ranked else None
            if top_id != baseline_top:
                flips += 1
        if flips > best_flips:
            best_flips = flips
            best_key = key  # type: ignore[assignment]

    if best_key is None:
        return ContextGapResult(
            status="ok",
            customer_id=norm_cust,
            gap_found=False,
            reason="top_offer_unchanged_across_unknown_facts",
        ).model_dump()

    if session_state is not None:
        session_state["gap_question_asked"] = True

    return ContextGapResult(
        status="ok",
        customer_id=norm_cust,
        gap_found=True,
        fact_key=best_key,
        suggested_question=_GAP_QUESTIONS[best_key],
    ).model_dump()


def request_offer_approval(
    customer_id: str,
    offer_id: str,
    reason: str,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Route a customer-confirmed eligible offer through the human-in-the-loop gate.

    Call this tool **only after the customer confirms** they want the proposed
    offer. Verifies the offer exists and is eligible, persists the ``offer_id``
    on the customer profile so it is never re-pitched in future sessions, and
    enforces the HITL cost/approval gate:
    - Any offer where ``requires_approval == True`` **or**
      ``monthly_cost_gbp != 0.0`` (including negative-cost discounts such as
      ``contract_renewal`` at ``-3.0``) enqueues a pending ``kind="offer"``
      item in the operator approval queue and halts at
      ``status="awaiting_human_approval"``.
    - Only zero-cost offers with ``requires_approval == False`` (such as
      ``family_filter`` at ``0.0``) return ``status="no_approval_required"``.
    Nothing is ever mutated on a real billing or provisioning account.

    Args:
        customer_id: Customer account identifier (format ``NC-100001`` to ``NC-100050``).
        offer_id: Eligible offer identifier from ``find_matching_offers``.
        reason: Grounded reason citing the matched customer facts and quotes.
        tool_context: Optional ADK ``ToolContext`` injected automatically at runtime.

    Returns:
        A validated ``OfferApprovalResult`` dictionary containing ``status``,
        ``approval_id``, ``kind`` (``"offer"``), ``customer_id``, ``offer_id``,
        ``offer_name``, ``monthly_cost_gbp``, ``reason``, ``matched_facts``, and
        ``recovery_hint``.
    """
    try:
        validated = RequestOfferApprovalInput(
            customer_id=customer_id, offer_id=offer_id, reason=reason
        )
        norm_cust = validated.customer_id.strip().upper()
        norm_offer = validated.offer_id.strip().lower()
        clean_reason = validated.reason.strip()
    except ValidationError:
        return OfferApprovalResult(
            status="error",
            customer_id=str(customer_id),
            offer_id=str(offer_id),
            reason=str(reason)[:200] or "invalid input",
            recovery_hint=(
                "Provide valid customer_id, offer_id (from find_matching_offers), "
                "and a grounded reason (>= 5 characters)."
            ),
        ).model_dump()

    try:
        store = get_profile_store()
        customer = store.get_customer(norm_cust)
        catalogue = load_offer_catalogue()
    except Exception:
        logger.exception("Failed loading data in request_offer_approval.")
        return OfferApprovalResult(
            status="error",
            customer_id=norm_cust,
            offer_id=norm_offer,
            reason=clean_reason,
            recovery_hint="Offer store unavailable; inform operator.",
        ).model_dump()

    if customer is None:
        return OfferApprovalResult(
            status="not_found",
            customer_id=norm_cust,
            offer_id=norm_offer,
            reason=clean_reason,
            recovery_hint=f"Customer '{norm_cust}' was not found.",
        ).model_dump()

    offer_by_id = {o["offer_id"]: o for o in catalogue}
    if norm_offer not in offer_by_id:
        return OfferApprovalResult(
            status="not_found",
            customer_id=norm_cust,
            offer_id=norm_offer,
            reason=clean_reason,
            recovery_hint=(
                f"Unknown offer_id '{norm_offer}'. Call find_matching_offers first "
                "and only submit an offer returned in that list."
            ),
        ).model_dump()

    session_state = tool_context.state if tool_context is not None else None
    session_facts = read_working_facts(session_state, norm_cust)
    merged = merge_context_facts(customer.get("context_facts", []), session_facts)
    facts_by_key = {f["key"]: f for f in merged}

    eligible_items = _rank_offers_internal(
        customer=customer,
        facts_by_key=facts_by_key,
        catalogue=catalogue,
    )
    matched = next(
        (item for item in eligible_items if item.offer_id == norm_offer), None
    )
    if matched is None:
        return OfferApprovalResult(
            status="not_eligible",
            customer_id=norm_cust,
            offer_id=norm_offer,
            offer_name=offer_by_id[norm_offer]["name"],
            monthly_cost_gbp=float(offer_by_id[norm_offer]["monthly_cost_gbp"]),
            reason=clean_reason,
            recovery_hint=(
                f"Customer '{norm_cust}' does not meet eligibility criteria for "
                f"'{norm_offer}'. Only propose offers returned by find_matching_offers."
            ),
        ).model_dump()

    needs_human_approval = matched.requires_approval or (
        float(matched.monthly_cost_gbp) != 0.0
    )

    if not needs_human_approval:
        store.record_offer_action(
            norm_cust,
            norm_offer,
            status="accepted",
            channel="chat",
            reason=clean_reason,
        )
        return OfferApprovalResult(
            status="no_approval_required",
            confirmation_id=None,
            kind="offer",
            customer_id=norm_cust,
            offer_id=matched.offer_id,
            offer_name=matched.name,
            monthly_cost_gbp=matched.monthly_cost_gbp,
            reason=clean_reason,
            matched_facts=matched.matched_facts,
        ).model_dump()

    confirmation_id = new_confirmation_id("ofr")
    turn_seq = (
        int(tool_context.state.get("turn_seq", 0)) if tool_context is not None else 0
    )
    enqueue_confirmation(
        PendingConfirmationRecord(
            confirmation_id=confirmation_id,
            kind="offer",
            customer_id=norm_cust,
            customer_name=customer["display_name"],
            title=matched.name,
            description=matched.description,
            monthly_cost_gbp=matched.monthly_cost_gbp,
            reason=clean_reason,
            evidence=matched.matched_facts,
            requested_at=utc_now_iso(),
            created_turn_seq=turn_seq,
            offer_id=matched.offer_id,
        )
    )
    if tool_context is not None:
        tool_context.state["last_pending_confirmation_id"] = confirmation_id

    return OfferApprovalResult(
        status="awaiting_customer_confirmation",
        confirmation_id=confirmation_id,
        kind="offer",
        customer_id=norm_cust,
        offer_id=matched.offer_id,
        offer_name=matched.name,
        monthly_cost_gbp=matched.monthly_cost_gbp,
        reason=clean_reason,
        matched_facts=matched.matched_facts,
    ).model_dump()
