"""Deterministic troubleshooting SOP rule engine and HITL approval queue store.

Loads ``data/policies/troubleshooting_rules.json`` (``SOP-R1``..``SOP-R6``),
maintains troubleshooting progression inside ADK session state, and validates
prerequisites in Python so hardware resets and home engineer bookings cannot
bypass safety rules.
"""

from __future__ import annotations

import functools
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from app.config import DATA_DIR
from app.tools.schemas import FAULT_CODES

RULES_JSON_PATH = DATA_DIR / "policies" / "troubleshooting_rules.json"
SOP_STATE_KEY = "sop_state"

DiagnosticStepName = Literal["soft_restart", "factory_reset", "wired_check"]
DiagnosticOutcome = Literal["resolved", "unresolved", "skipped_unsafe"]

VALID_DIAGNOSTIC_STEPS: tuple[DiagnosticStepName, ...] = (
    "soft_restart",
    "factory_reset",
    "wired_check",
)
VALID_DIAGNOSTIC_OUTCOMES: tuple[DiagnosticOutcome, ...] = (
    "resolved",
    "unresolved",
    "skipped_unsafe",
)

FACTORY_RESET_WARNING = (
    "WARNING (KB-002 / SOP-R4): A 10-second pinhole factory reset takes up to "
    "10 minutes to recover and permanently wipes any custom Wi-Fi SSID name, "
    "custom Wi-Fi password, parental schedules, static IPs, and port-forwarding "
    "rules — reverting the Nimbus Hub 4 to the credentials printed on its rear sticker."
)

ENGINEER_PREP_CHECKLIST: tuple[str, ...] = (
    "An adult aged 18 or over must remain present for the entire 5-hour AM (08:00-13:00) or PM (13:00-18:00) window.",
    "Clear at least 1 metre of unobstructed access around the master wall socket, Nimbus Fibre ONT, and Nimbus Hub 4.",
    "Leave both the Nimbus Fibre ONT and Nimbus Hub 4 plugged into mains power and switched on for arrival diagnostics.",
    "Ensure household pets are secured in a separate room and ground-level external entry boxes are accessible.",
)


@dataclass(frozen=True)
class SopValidationResult:
    """Result of checking a troubleshooting action against ``SOP-R1``..``SOP-R6``."""

    allowed: bool
    status: Literal["ok", "prerequisites_not_met"]
    rule_id: str
    reason: str
    missing_prerequisites: list[str] = field(default_factory=list)
    recovery_hint: str | None = None


@dataclass
class PendingConfirmationRecord:
    """Two-step customer-confirmation HITL record (`offer` or `engineer_booking`)."""

    confirmation_id: str
    kind: Literal["offer", "engineer_booking"]
    customer_id: str
    customer_name: str
    title: str
    description: str
    monthly_cost_gbp: float
    reason: str
    evidence: list[str]
    requested_at: str
    created_turn_seq: int = 0
    slot_id: str | None = None
    slot_window: str | None = None
    offer_id: str | None = None
    status: Literal["pending", "confirmed", "declined"] = "pending"


@dataclass
class ActiveServiceAction:
    """Confirmed service action shown as a compact chip in the Customer context pane."""

    action_id: str
    kind: Literal["engineer_booking", "service_recovery"]
    customer_id: str
    label: str
    detail: str
    recorded_at: str


_PENDING_CONFIRMATIONS: dict[str, PendingConfirmationRecord] = {}
_ACTIVE_SERVICE_ACTIONS: dict[str, list[ActiveServiceAction]] = {}


def enqueue_confirmation(
    record: PendingConfirmationRecord,
) -> PendingConfirmationRecord:
    """Store a pending two-step customer-confirmation record."""
    _PENDING_CONFIRMATIONS[record.confirmation_id] = record
    return record


def get_confirmation(confirmation_id: str) -> PendingConfirmationRecord | None:
    """Look up a confirmation record by ID."""
    return _PENDING_CONFIRMATIONS.get(confirmation_id)


def list_pending_confirmations(
    *,
    customer_id: str | None = None,
    kind: Literal["offer", "engineer_booking"] | None = None,
) -> list[PendingConfirmationRecord]:
    """Return pending customer confirmations, optionally filtered by customer or kind."""
    items = [r for r in _PENDING_CONFIRMATIONS.values() if r.status == "pending"]
    if customer_id is not None:
        norm = customer_id.strip().upper()
        items = [r for r in items if r.customer_id == norm]
    if kind is not None:
        items = [r for r in items if r.kind == kind]
    return items


def record_active_service_action(action: ActiveServiceAction) -> ActiveServiceAction:
    """Record a confirmed service action (booked engineer or 4G backup hub) for UI display."""
    norm = action.customer_id.strip().upper()
    bucket = _ACTIVE_SERVICE_ACTIONS.setdefault(norm, [])
    # Deduplicate by (kind, label)
    if not any(a.kind == action.kind and a.label == action.label for a in bucket):
        bucket.append(action)
    return action


def list_active_service_actions(customer_id: str) -> list[ActiveServiceAction]:
    """Return active/confirmed service actions for ``customer_id``."""
    return list(_ACTIVE_SERVICE_ACTIONS.get(customer_id.strip().upper(), []))


def get_confirmed_engineer_booking(
    customer_id: str,
) -> tuple[ActiveServiceAction | None, PendingConfirmationRecord | None]:
    """Return confirmed engineer booking action and/or record for ``customer_id`` if any."""
    norm = customer_id.strip().upper()
    confirmed_rec = next(
        (
            r
            for r in reversed(list(_PENDING_CONFIRMATIONS.values()))
            if r.customer_id == norm
            and r.kind == "engineer_booking"
            and r.status == "confirmed"
        ),
        None,
    )
    active_act = next(
        (
            a
            for a in _ACTIVE_SERVICE_ACTIONS.get(norm, [])
            if a.kind == "engineer_booking"
        ),
        None,
    )
    return active_act, confirmed_rec


def get_pending_engineer_booking(
    customer_id: str,
) -> PendingConfirmationRecord | None:
    """Return any currently pending engineer booking confirmation for ``customer_id``."""
    norm = customer_id.strip().upper()
    return next(
        (
            r
            for r in _PENDING_CONFIRMATIONS.values()
            if r.customer_id == norm
            and r.kind == "engineer_booking"
            and r.status == "pending"
        ),
        None,
    )


def clear_customer_service_actions(customer_id: str) -> None:
    """Clear active service actions & engineer confirmations when a fault is resolved."""
    norm = customer_id.strip().upper()
    _ACTIVE_SERVICE_ACTIONS.pop(norm, None)
    for cid in [
        k
        for k, r in _PENDING_CONFIRMATIONS.items()
        if r.customer_id == norm and r.kind == "engineer_booking"
    ]:
        _PENDING_CONFIRMATIONS.pop(cid, None)


def resolve_confirmation(
    confirmation_id: str,
    *,
    confirmed: bool,
    current_turn_seq: int | None = None,
    via_ui: bool = False,
) -> tuple[str, PendingConfirmationRecord | None, str | None]:
    """Commit or cancel a pending customer confirmation with same-turn bypass protection.

    Returns ``(status, record, recovery_hint)`` where ``status`` is one of:
    ``"confirmed"``, ``"declined"``, ``"same_turn_blocked"``, ``"not_found"``,
    or ``"already_resolved"``.
    """
    rec = _PENDING_CONFIRMATIONS.get(confirmation_id)
    if rec is None:
        return (
            "not_found",
            None,
            f"No pending confirmation found with id '{confirmation_id}'.",
        )

    if rec.status != "pending":
        return (
            "already_resolved",
            rec,
            f"Confirmation '{confirmation_id}' was already marked '{rec.status}'.",
        )

    # Enforce two-step HITL lock: LLM cannot confirm in the same turn it created the request
    if (
        not via_ui
        and current_turn_seq is not None
        and current_turn_seq <= rec.created_turn_seq
    ):
        return (
            "same_turn_blocked",
            rec,
            "Cannot confirm a pending action in the same turn it was created. "
            "Wait for the customer's explicit confirmation on a subsequent turn "
            "or via the inline Confirm/Cancel button.",
        )

    rec.status = "confirmed" if confirmed else "declined"
    if confirmed and rec.kind == "engineer_booking":
        record_active_service_action(
            ActiveServiceAction(
                action_id=rec.confirmation_id,
                kind="engineer_booking",
                customer_id=rec.customer_id,
                label=f"Engineer booked: {rec.slot_window or rec.slot_id}",
                detail=rec.description,
                recorded_at=utc_now_iso(),
            )
        )
    return (rec.status, rec, None)


def clear_pending_confirmations() -> None:
    """Clear in-memory confirmations and active service actions (used for test isolation)."""
    _PENDING_CONFIRMATIONS.clear()
    _ACTIVE_SERVICE_ACTIONS.clear()


def new_confirmation_id(prefix: str = "cfm") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@functools.lru_cache(maxsize=2)
def load_troubleshooting_rules(path: Path = RULES_JSON_PATH) -> dict[str, Any]:
    """Load and cache ``data/policies/troubleshooting_rules.json``."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    by_id = {r["rule_id"]: r for r in doc.get("rules", [])}
    doc["rules_by_id"] = by_id
    return doc


def get_rule_definition(rule_id: str) -> dict[str, Any]:
    """Return the JSON rule object for ``SOP-R1``..``SOP-R6``."""
    rules_by_id = load_troubleshooting_rules()["rules_by_id"]
    return dict(rules_by_id[rule_id])


def default_sop_state() -> dict[str, Any]:
    """Initial per-session troubleshooting SOP state dictionary."""
    return {
        "outage_checked": False,
        "active_outage": False,
        "outage_postcode_area": None,
        "safe_to_remediate": None,
        "router_checked": False,
        "firmware_updating": False,
        "wan_link": None,
        "ont_los_led": None,
        "diagnosed_fault_code": None,
        "soft_restart_done": False,
        "soft_restart_outcome": None,
        "wired_check_done": False,
        "wired_check_outcome": None,
        "factory_reset_done": False,
        "factory_reset_outcome": None,
        "steps_log": [],
    }


def get_or_init_sop_state(session_state: dict[str, Any]) -> dict[str, Any]:
    """Fetch or initialize ``sop_state`` inside an ADK session state mapping."""
    existing = session_state.get(SOP_STATE_KEY)
    if not isinstance(existing, dict):
        fresh = default_sop_state()
        session_state[SOP_STATE_KEY] = fresh
        return fresh
    merged = default_sop_state()
    merged.update(existing)
    session_state[SOP_STATE_KEY] = merged
    return merged


def get_sop_checklist(session_state: dict[str, Any] | None) -> dict[str, bool]:
    """Return compact boolean SOP checklist view for UI rendering and diagnostics."""
    if not session_state:
        return {
            "outage_checked": False,
            "router_checked": False,
            "soft_restart_done": False,
        }
    sop = get_or_init_sop_state(session_state)
    return {
        "outage_checked": bool(sop["outage_checked"]),
        "router_checked": bool(sop["router_checked"]),
        "soft_restart_done": bool(sop["soft_restart_done"]),
    }


def record_outage_check_in_state(
    session_state: dict[str, Any],
    *,
    postcode_area: str,
    is_incident: bool,
    safe_to_remediate: bool | None,
) -> dict[str, Any]:
    """Update session SOP state when ``lookup_area_network_status`` completes."""
    sop = get_or_init_sop_state(session_state)
    sop["outage_checked"] = True
    sop["active_outage"] = is_incident
    sop["outage_postcode_area"] = postcode_area
    sop["safe_to_remediate"] = safe_to_remediate
    session_state[SOP_STATE_KEY] = sop
    return sop


def record_router_check_in_state(
    session_state: dict[str, Any],
    *,
    router: dict[str, Any],
) -> dict[str, Any]:
    """Update session SOP state when ``check_router_status`` completes."""
    sop = get_or_init_sop_state(session_state)
    sop["router_checked"] = True
    sop["firmware_updating"] = bool(router.get("firmware_updating", False))
    sop["wan_link"] = router.get("wan_link")
    sop["ont_los_led"] = router.get("ont_los_led")
    session_state[SOP_STATE_KEY] = sop
    return sop


def validate_router_check(session_state: dict[str, Any]) -> SopValidationResult:
    """Enforce ``SOP-R1`` before ``check_router_status``: area outage check comes first."""
    sop = get_or_init_sop_state(session_state)
    if not sop["outage_checked"]:
        rule = get_rule_definition("SOP-R1")
        return SopValidationResult(
            allowed=False,
            status="prerequisites_not_met",
            rule_id="SOP-R1",
            reason=(
                "Area network status has not been checked yet. SOP-R1 requires "
                "checking for an active postcode area outage before inspecting "
                "premises router telemetry."
            ),
            missing_prerequisites=["outage_checked"],
            recovery_hint=rule["recovery_hint"],
        )
    return SopValidationResult(
        allowed=True,
        status="ok",
        rule_id="SOP-R3",
        reason="Area status already checked; router telemetry inspection permitted.",
    )


def validate_and_record_diagnostic_step(
    session_state: dict[str, Any] | None,
    *,
    customer_router: dict[str, Any],
    area_record: dict[str, Any] | None,
    step: str,
    outcome: str,
    notes: str = "",
) -> SopValidationResult:
    """Validate a customer diagnostic step against ``SOP-R1`` and ``SOP-R4`` and record it."""
    sop = (
        get_or_init_sop_state(session_state)
        if session_state is not None
        else default_sop_state()
    )

    area_incident = bool(
        sop["active_outage"]
        or (area_record is not None and area_record.get("status") == "incident")
    )
    fw_updating = bool(
        sop["firmware_updating"] or customer_router.get("firmware_updating", False)
    )

    # SOP-R1: If session state is active, require outage check first
    if session_state is not None and not sop["outage_checked"]:
        rule = get_rule_definition("SOP-R1")
        return SopValidationResult(
            allowed=False,
            status="prerequisites_not_met",
            rule_id="SOP-R1",
            reason=(
                "Area outage check has not been performed yet. Run "
                "lookup_area_network_status before guiding hardware steps."
            ),
            missing_prerequisites=["outage_checked"],
            recovery_hint=rule["recovery_hint"],
        )

    if step == "factory_reset":
        if area_incident:
            rule = get_rule_definition("SOP-R1")
            return SopValidationResult(
                allowed=False,
                status="prerequisites_not_met",
                rule_id="SOP-R1",
                reason=(
                    "Factory reset is strictly blocked during an active postcode area "
                    "outage (SOP-R1 / KB-002)."
                ),
                missing_prerequisites=["no_explaining_outage"],
                recovery_hint=(
                    "Do NOT instruct the customer to factory-reset their Nimbus Hub 4 "
                    "during an active area outage. Share the verbatim outage message "
                    "and estimated_restoration instead."
                ),
            )
        if fw_updating:
            rule = get_rule_definition("SOP-R4")
            return SopValidationResult(
                allowed=False,
                status="prerequisites_not_met",
                rule_id="SOP-R4",
                reason=(
                    "Factory reset is strictly blocked while Nimbus Hub 4 firmware is "
                    "updating (flashing white LED, SOP-R4 / KB-002)."
                ),
                missing_prerequisites=["firmware_not_updating"],
                recovery_hint=(
                    "Nimbus Hub 4 firmware_updating is true (flashing white LED). "
                    "Instruct the customer NOT to unplug or reset the router and wait "
                    "up to 10 minutes for the update to complete."
                ),
            )
        if outcome != "skipped_unsafe" and (
            not sop["soft_restart_done"] or sop["soft_restart_outcome"] != "unresolved"
        ):
            rule = get_rule_definition("SOP-R4")
            return SopValidationResult(
                allowed=False,
                status="prerequisites_not_met",
                rule_id="SOP-R4",
                reason=(
                    "Factory reset is blocked before a 30-second soft restart has been "
                    "attempted and recorded as 'unresolved' (SOP-R4 / KB-002)."
                ),
                missing_prerequisites=["soft_restart_unresolved"],
                recovery_hint=rule["recovery_hint"],
            )

    if step == "soft_restart" and fw_updating and outcome != "skipped_unsafe":
        return SopValidationResult(
            allowed=False,
            status="prerequisites_not_met",
            rule_id="SOP-R4",
            reason=(
                "Power-cycling / soft restart is blocked while Nimbus Hub 4 firmware "
                "is actively updating (flashing white LED, SOP-R4 / KB-002)."
            ),
            missing_prerequisites=["firmware_not_updating"],
            recovery_hint=(
                "Do NOT power-cycle the Nimbus Hub 4 while firmware_updating is true. "
                "Record outcome='skipped_unsafe' if documenting the firmware lock, and "
                "ask the customer to wait 10 minutes."
            ),
        )

    # Record allowed step into session SOP state
    if step == "soft_restart":
        sop["soft_restart_done"] = True
        sop["soft_restart_outcome"] = outcome
    elif step == "factory_reset":
        sop["factory_reset_done"] = True
        sop["factory_reset_outcome"] = outcome
    elif step == "wired_check":
        sop["wired_check_done"] = True
        sop["wired_check_outcome"] = outcome

    sop["steps_log"].append(
        {
            "step": step,
            "outcome": outcome,
            "notes": notes,
        }
    )
    if session_state is not None:
        session_state[SOP_STATE_KEY] = sop

    return SopValidationResult(
        allowed=True,
        status="ok",
        rule_id="SOP-R4",
        reason=f"Recorded diagnostic step '{step}' with outcome '{outcome}'.",
    )


def validate_engineer_booking(
    session_state: dict[str, Any] | None,
    *,
    area_record: dict[str, Any] | None,
    fault_code: str,
) -> SopValidationResult:
    """Enforce ``SOP-R1``, ``SOP-R2``, ``SOP-R5``, and ``SOP-R6`` before engineer booking."""
    sop = (
        get_or_init_sop_state(session_state)
        if session_state is not None
        else default_sop_state()
    )

    if fault_code not in FAULT_CODES:
        return SopValidationResult(
            allowed=False,
            status="prerequisites_not_met",
            rule_id="SOP-R6",
            reason=f"Invalid fault_code '{fault_code}'.",
            missing_prerequisites=["valid_fault_code"],
            recovery_hint=(
                f"Pass one of the six valid fault codes: {', '.join(FAULT_CODES)}."
            ),
        )

    # Check SOP-R2 unsafe remediation lock (even before or alongside outage check)
    area_safe = (
        bool(area_record.get("safe_to_remediate", True))
        if area_record is not None
        else sop["safe_to_remediate"]
    )
    if area_safe is False or sop["safe_to_remediate"] is False:
        rule = get_rule_definition("SOP-R2")
        return SopValidationResult(
            allowed=False,
            status="prerequisites_not_met",
            rule_id="SOP-R2",
            reason=(
                "Standard premises engineer visits are blocked because "
                "safe_to_remediate is false in this postcode area (SOP-R2)."
            ),
            missing_prerequisites=["safe_to_remediate"],
            recovery_hint=rule["recovery_hint"],
        )

    # Check SOP-R5 in-home Wi-Fi coverage exclusion
    if fault_code == "WIFI_DEAD_ZONES":
        rule = get_rule_definition("SOP-R5")
        return SopValidationResult(
            allowed=False,
            status="prerequisites_not_met",
            rule_id="SOP-R5",
            reason=(
                "WIFI_DEAD_ZONES is an in-home wireless coverage issue; home line "
                "engineer visits are not eligible (SOP-R5 / KB-003)."
            ),
            missing_prerequisites=["not_wifi_dead_zones"],
            recovery_hint=rule["recovery_hint"],
        )

    # Check SOP-R1 outage checked & no active explaining outage
    if not sop["outage_checked"]:
        rule = get_rule_definition("SOP-R1")
        return SopValidationResult(
            allowed=False,
            status="prerequisites_not_met",
            rule_id="SOP-R1",
            reason=(
                "Area network status has not been checked yet (SOP-R1). Run "
                "lookup_area_network_status before considering an engineer visit."
            ),
            missing_prerequisites=["outage_checked"],
            recovery_hint=rule["recovery_hint"],
        )

    area_incident = bool(
        sop["active_outage"]
        or (area_record is not None and area_record.get("status") == "incident")
    )
    if area_incident:
        return SopValidationResult(
            allowed=False,
            status="prerequisites_not_met",
            rule_id="SOP-R1",
            reason=(
                "Home engineer booking is blocked during an active postcode area "
                "outage (SOP-R1 / KB-003). Network engineers are already working on "
                "the shared area incident."
            ),
            missing_prerequisites=["no_explaining_outage"],
            recovery_hint=(
                "Do NOT book a home engineer while an area outage is active. Share "
                "the verbatim customer_message and estimated_restoration instead."
            ),
        )

    # Check remaining SOP-R6 prerequisites (router_checked + soft_restart unresolved)
    missing: list[str] = []
    if not sop["router_checked"]:
        missing.append("router_checked")
    if not sop["soft_restart_done"]:
        missing.append("soft_restart_done")
    elif sop["soft_restart_outcome"] != "unresolved":
        missing.append("soft_restart_unresolved")

    if missing:
        rule = get_rule_definition("SOP-R6")
        return SopValidationResult(
            allowed=False,
            status="prerequisites_not_met",
            rule_id="SOP-R6",
            reason=(
                "Engineer booking prerequisites are incomplete in this session: "
                f"missing {', '.join(missing)} (SOP-R6 / KB-003)."
            ),
            missing_prerequisites=missing,
            recovery_hint=rule["recovery_hint"],
        )

    return SopValidationResult(
        allowed=True,
        status="ok",
        rule_id="SOP-R6",
        reason="All SOP-R6 engineer dispatch prerequisites satisfied.",
    )
