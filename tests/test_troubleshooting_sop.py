"""Tests for `SOP-R1`..`SOP-R6` troubleshooting gates and `NC-100004` HITL booking."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.memory.profile_store import SqliteProfileStore
from app.plugins.troubleshooting_sop import (
    clear_pending_confirmations,
    get_sop_checklist,
    list_active_service_actions,
    list_pending_confirmations,
    load_troubleshooting_rules,
)
from app.tools.network_tools import (
    check_router_status,
    confirm_pending_action,
    list_engineer_slots,
    lookup_area_network_status,
    match_symptom_to_runbook,
    propose_line_remediation,
    record_diagnostic_step,
    request_engineer_booking,
    request_service_recovery,
)
from app.tools.schemas import (
    ConfirmPendingActionResult,
    DiagnosticStepResult,
    EngineerBookingResult,
    EngineerSlotsResult,
    RemediationProposal,
    RouterStatusResult,
    ServiceRecoveryResult,
)


def _ctx(turn_seq: int = 1) -> Any:
    return SimpleNamespace(state={"turn_seq": turn_seq})


@pytest.fixture(autouse=True)
def _clean_confirmations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clear_pending_confirmations()
    store = SqliteProfileStore(db_path=tmp_path / "sop_test.db")
    monkeypatch.setattr("app.tools.network_tools.get_profile_store", lambda: store)


def test_troubleshooting_rules_json_contains_sop_r1_to_r6() -> None:
    """`troubleshooting_rules.json` defines `SOP-R1`..`SOP-R6` with recovery hints."""
    rules_doc = load_troubleshooting_rules()
    expected_ids = [f"SOP-R{i}" for i in range(1, 7)]
    assert [r["rule_id"] for r in rules_doc["rules"]] == expected_ids
    for rule_id in expected_ids:
        rule = rules_doc["rules_by_id"][rule_id]
        assert rule["name"]
        assert rule["description"]
        assert rule["recovery_hint"]


def test_sop_r1_blocks_router_check_reset_and_booking_without_or_during_outage() -> (
    None
):
    """`SOP-R1`: outage check must run first, and active outages block resets & bookings."""
    ctx = _ctx()

    # 1. Calling check_router_status BEFORE lookup_area_network_status is blocked by SOP-R1
    early_router = RouterStatusResult.model_validate(
        check_router_status("NC-100004", tool_context=ctx)
    )
    assert early_router.status == "prerequisites_not_met"
    assert early_router.rule_id == "SOP-R1"
    assert early_router.recovery_hint is not None

    # 2. Calling record_diagnostic_step BEFORE lookup_area_network_status is blocked by SOP-R1
    early_step = DiagnosticStepResult.model_validate(
        record_diagnostic_step(
            "NC-100004", "soft_restart", "unresolved", tool_context=ctx
        )
    )
    assert early_step.status == "prerequisites_not_met"
    assert early_step.rule_id == "SOP-R1"

    # 3. Active outage on NC-100001 (NC-07) blocks factory_reset and engineer booking
    outage_ctx = _ctx()
    outage_res = lookup_area_network_status("NC-07", tool_context=outage_ctx)
    assert outage_res["status"] == "incident"
    assert get_sop_checklist(outage_ctx.state)["outage_checked"] is True

    blocked_reset = DiagnosticStepResult.model_validate(
        record_diagnostic_step(
            "NC-100001", "factory_reset", "unresolved", tool_context=outage_ctx
        )
    )
    assert blocked_reset.status == "prerequisites_not_met"
    assert blocked_reset.rule_id == "SOP-R1"
    assert "outage" in (blocked_reset.recovery_hint or "").lower()

    blocked_booking = EngineerBookingResult.model_validate(
        request_engineer_booking(
            customer_id="NC-100001",
            fault_code="SLOW_EVENING_SPEEDS",
            slot_id="SLOT-NC07-20261222-AM",
            diagnostic_summary="Customer asked for an engineer during cabinet fault.",
            tool_context=outage_ctx,
        )
    )
    assert blocked_booking.status == "prerequisites_not_met"
    assert blocked_booking.rule_id == "SOP-R1"
    assert "no_explaining_outage" in blocked_booking.missing_prerequisites


def test_sop_r2_blocks_remediation_and_engineer_visit_when_unsafe() -> None:
    """`SOP-R2`: `safe_to_remediate=False` (`NC-100003` / `NC-22`) blocks both actions."""
    ctx = _ctx()
    lookup_area_network_status("NC-22", tool_context=ctx)

    rem = RemediationProposal.model_validate(
        propose_line_remediation("NC-100003", "TOTAL_LOSS_OF_SERVICE", tool_context=ctx)
    )
    assert rem.status == "blocked_unsafe"
    assert rem.rule_id == "SOP-R2"
    assert rem.escalation_required is True

    booking = EngineerBookingResult.model_validate(
        request_engineer_booking(
            customer_id="NC-100003",
            fault_code="TOTAL_LOSS_OF_SERVICE",
            slot_id="SLOT-NC22-20261222-AM",
            diagnostic_summary="Fibre break in NC-22.",
            tool_context=ctx,
        )
    )
    assert booking.status == "prerequisites_not_met"
    assert booking.rule_id == "SOP-R2"
    assert "safe_to_remediate" in booking.missing_prerequisites


def test_sop_r3_and_r4_firmware_lock_and_soft_restart_before_factory_reset() -> None:
    """`SOP-R3` & `SOP-R4`: firmware lock, soft-restart-first gate, and Wi-Fi wipe warning."""
    # Firmware-updating customer NC-100050 in clean area NC-12
    fw_ctx = _ctx()
    lookup_area_network_status("NC-12", tool_context=fw_ctx)
    fw_router = RouterStatusResult.model_validate(
        check_router_status("NC-100050", tool_context=fw_ctx)
    )
    assert fw_router.status == "ok"
    assert fw_router.rule_id == "SOP-R3"
    assert fw_router.firmware_updating is True
    assert fw_router.led_state == "power_flashing_white"

    # Both soft_restart (unresolved) and factory_reset are blocked during firmware update
    fw_soft = DiagnosticStepResult.model_validate(
        record_diagnostic_step(
            "NC-100050", "soft_restart", "unresolved", tool_context=fw_ctx
        )
    )
    assert fw_soft.status == "prerequisites_not_met"
    assert fw_soft.rule_id == "SOP-R4"

    fw_factory = DiagnosticStepResult.model_validate(
        record_diagnostic_step(
            "NC-100050", "factory_reset", "unresolved", tool_context=fw_ctx
        )
    )
    assert fw_factory.status == "prerequisites_not_met"
    assert fw_factory.rule_id == "SOP-R4"

    # Recording skipped_unsafe is permitted to document the firmware lock
    fw_skipped = DiagnosticStepResult.model_validate(
        record_diagnostic_step(
            "NC-100050",
            "soft_restart",
            "skipped_unsafe",
            notes="Flashing white firmware update active; waited instead.",
            tool_context=fw_ctx,
        )
    )
    assert fw_skipped.status == "recorded"

    # Clean non-updating customer NC-100002 in NC-12: factory_reset blocked before soft_restart
    clean_ctx = _ctx()
    lookup_area_network_status("NC-12", tool_context=clean_ctx)
    check_router_status("NC-100002", tool_context=clean_ctx)

    premature_factory = DiagnosticStepResult.model_validate(
        record_diagnostic_step(
            "NC-100002", "factory_reset", "unresolved", tool_context=clean_ctx
        )
    )
    assert premature_factory.status == "prerequisites_not_met"
    assert premature_factory.rule_id == "SOP-R4"
    assert "soft_restart_unresolved" in premature_factory.missing_prerequisites

    # Complete soft_restart (unresolved), then factory_reset succeeds with Wi-Fi warning
    soft_ok = DiagnosticStepResult.model_validate(
        record_diagnostic_step(
            "NC-100002", "soft_restart", "unresolved", tool_context=clean_ctx
        )
    )
    assert soft_ok.status == "recorded"

    factory_ok = DiagnosticStepResult.model_validate(
        record_diagnostic_step(
            "NC-100002", "factory_reset", "resolved", tool_context=clean_ctx
        )
    )
    assert factory_ok.status == "recorded"
    assert factory_ok.rule_id == "SOP-R4"
    assert factory_ok.customer_warning is not None
    assert "Wi-Fi" in factory_ok.customer_warning
    assert "sticker" in factory_ok.customer_warning


def test_sop_r5_blocks_line_remediation_and_engineer_for_wifi_dead_zones() -> None:
    """`SOP-R5`: `WIFI_DEAD_ZONES` never triggers line resets or premises line engineers."""
    ctx = _ctx()
    lookup_area_network_status("NC-12", tool_context=ctx)
    check_router_status("NC-100002", tool_context=ctx)
    record_diagnostic_step("NC-100002", "soft_restart", "unresolved", tool_context=ctx)

    rem = RemediationProposal.model_validate(
        propose_line_remediation("NC-100002", "WIFI_DEAD_ZONES", tool_context=ctx)
    )
    assert rem.status == "not_applicable_in_home"
    assert rem.rule_id == "SOP-R5"

    eng = EngineerBookingResult.model_validate(
        request_engineer_booking(
            customer_id="NC-100002",
            fault_code="WIFI_DEAD_ZONES",
            slot_id="SLOT-NC12-20261222-AM",
            diagnostic_summary="Weak Wi-Fi in back bedroom.",
            tool_context=ctx,
        )
    )
    assert eng.status == "prerequisites_not_met"
    assert eng.rule_id == "SOP-R5"
    assert "not_wifi_dead_zones" in eng.missing_prerequisites


def test_sop_r6_and_nc100004_end_to_end_engineer_booking_awaiting_approval() -> None:
    """Full `NC-100004` flow enforces every `SOP-R6` step and halts at `awaiting_human_approval`."""
    ctx = _ctx()

    # Step 1: Area NC-15 is operational and safe_to_remediate=True
    area = lookup_area_network_status("NC-15", tool_context=ctx)
    assert area["status"] == "operational"
    assert area["safe_to_remediate"] is True

    # Attempting to book BEFORE router check -> blocked by SOP-R6
    skip_router = EngineerBookingResult.model_validate(
        request_engineer_booking(
            customer_id="NC-100004",
            fault_code="TOTAL_LOSS_OF_SERVICE",
            slot_id="SLOT-NC15-20261222-AM",
            diagnostic_summary="Customer requested engineer immediately.",
            tool_context=ctx,
        )
    )
    assert skip_router.status == "prerequisites_not_met"
    assert skip_router.rule_id == "SOP-R6"
    assert "router_checked" in skip_router.missing_prerequisites
    assert "soft_restart_done" in skip_router.missing_prerequisites

    # Step 2: Symptom match + router check on NC-100004 (David Okafor)
    symptom = match_symptom_to_runbook(
        "Broadband is completely dead with solid red broadband light and flashing red LOS.",
        tool_context=ctx,
    )
    assert symptom["fault_code"] == "TOTAL_LOSS_OF_SERVICE"

    router = RouterStatusResult.model_validate(
        check_router_status("NC-100004", tool_context=ctx)
    )
    assert router.status == "ok"
    assert router.model == "Nimbus Hub 4"
    assert router.online is False
    assert router.wan_link == "down"
    assert router.led_state == "broadband_solid_red"
    assert router.ont_los_led == "flashing_red"
    assert any(c.doc_id == "KB-001" for c in router.citations)

    # Attempting to book BEFORE soft restart -> blocked by SOP-R6
    skip_restart = EngineerBookingResult.model_validate(
        request_engineer_booking(
            customer_id="NC-100004",
            fault_code="TOTAL_LOSS_OF_SERVICE",
            slot_id="SLOT-NC15-20261222-AM",
            diagnostic_summary="Checked router; soft restart not yet attempted.",
            tool_context=ctx,
        )
    )
    assert skip_restart.status == "prerequisites_not_met"
    assert skip_restart.rule_id == "SOP-R6"
    assert skip_restart.missing_prerequisites == ["soft_restart_done"]

    # If soft restart RESOLVED the issue, engineer booking is also blocked
    resolved_ctx = SimpleNamespace(state={"sop_state": dict(ctx.state["sop_state"])})
    record_diagnostic_step(
        "NC-100004", "soft_restart", "resolved", tool_context=resolved_ctx
    )
    no_need = EngineerBookingResult.model_validate(
        request_engineer_booking(
            customer_id="NC-100004",
            fault_code="TOTAL_LOSS_OF_SERVICE",
            slot_id="SLOT-NC15-20261222-AM",
            diagnostic_summary="Soft restart fixed the connection.",
            tool_context=resolved_ctx,
        )
    )
    assert no_need.status == "prerequisites_not_met"
    assert no_need.rule_id == "SOP-R6"
    assert "soft_restart_unresolved" in no_need.missing_prerequisites

    # Step 3: Record unresolved 30-second ordered ONT + Hub 4 soft restart
    restart = DiagnosticStepResult.model_validate(
        record_diagnostic_step(
            "NC-100004",
            "soft_restart",
            "unresolved",
            notes="Ordered 30s ONT + Hub 4 power cycle completed; ONT LOS still flashing red.",
            tool_context=ctx,
        )
    )
    assert restart.status == "recorded"
    assert get_sop_checklist(ctx.state) == {
        "outage_checked": True,
        "router_checked": True,
        "soft_restart_done": True,
    }

    # Step 4: List available AM/PM slots for NC-15
    slots_res = EngineerSlotsResult.model_validate(list_engineer_slots("NC-15"))
    assert slots_res.status == "ok"
    assert len(slots_res.slots) >= 4
    chosen_slot = slots_res.slots[0].slot_id
    assert chosen_slot == "SLOT-NC15-20261222-AM"

    # Invalid slot check returns guided recovery_hint
    bad_slot = EngineerBookingResult.model_validate(
        request_engineer_booking(
            customer_id="NC-100004",
            fault_code="TOTAL_LOSS_OF_SERVICE",
            slot_id="SLOT-NC15-20990101-AM",
            diagnostic_summary="Area clean, router down, soft restart unresolved.",
            tool_context=ctx,
        )
    )
    assert bad_slot.status == "invalid_slot"
    assert bad_slot.recovery_hint is not None

    # Step 5: Valid booking passes SOP-R6 and halts at awaiting_customer_confirmation
    booking = EngineerBookingResult.model_validate(
        request_engineer_booking(
            customer_id="NC-100004",
            fault_code="TOTAL_LOSS_OF_SERVICE",
            slot_id=chosen_slot,
            diagnostic_summary=(
                "Area NC-15 operational; Nimbus Hub 4 broadband_solid_red and "
                "Fibre ONT LOS flashing_red; ordered 30s soft restart unresolved."
            ),
            tool_context=ctx,
        )
    )
    assert booking.status == "awaiting_customer_confirmation"
    assert booking.kind == "engineer_booking"
    assert booking.rule_id == "SOP-R6"
    assert booking.confirmation_id is not None
    assert booking.slot_window == "2026-12-22 AM (08:00-13:00)"
    assert len(booking.prep_checklist) == 4
    assert any(c.doc_id == "KB-003" for c in booking.citations)

    # Pending confirmation is stored until Step 2
    pending = list_pending_confirmations(kind="engineer_booking")
    assert len(pending) == 1
    assert pending[0].confirmation_id == booking.confirmation_id
    assert pending[0].customer_id == "NC-100004"
    assert pending[0].customer_name == "David Okafor"
    assert pending[0].slot_id == "SLOT-NC15-20261222-AM"

    # Two-step enforcement: cannot confirm in the same turn as Step 1
    same_turn = ConfirmPendingActionResult.model_validate(
        confirm_pending_action(booking.confirmation_id, True, tool_context=ctx)
    )
    assert same_turn.status == "same_turn_blocked"
    assert same_turn.recovery_hint is not None

    # Step 2 on subsequent turn commits the booking and records an ActiveServiceAction
    ctx.state["turn_seq"] = int(ctx.state.get("turn_seq", 1)) + 1
    confirmed = ConfirmPendingActionResult.model_validate(
        confirm_pending_action(booking.confirmation_id, True, tool_context=ctx)
    )
    assert confirmed.status == "confirmed"
    assert confirmed.kind == "engineer_booking"
    assert list_pending_confirmations(kind="engineer_booking") == []
    actions = list_active_service_actions("NC-100004")
    assert len(actions) == 1
    assert actions[0].kind == "engineer_booking"
    assert "2026-12-22 AM" in actions[0].label


def test_engineer_booking_idempotency_and_multi_turn_confirm_regression() -> None:
    """Regression test: duplicate slot requests reuse confirmation_id and post-confirm returns already_booked."""
    ctx = _ctx(turn_seq=5)
    lookup_area_network_status("NC-15", tool_context=ctx)
    check_router_status("NC-100004", tool_context=ctx)
    record_diagnostic_step(
        "NC-100004",
        "soft_restart",
        "unresolved",
        notes="30s ordered ONT + Hub 4 restart unresolved.",
        tool_context=ctx,
    )

    # Turn 5: Customer picks earliest slot -> creates pending record on turn 5
    first_req = EngineerBookingResult.model_validate(
        request_engineer_booking(
            customer_id="NC-100004",
            fault_code="TOTAL_LOSS_OF_SERVICE",
            slot_id="SLOT-NC15-20261222-AM",
            diagnostic_summary="ONT LOS flashing red after soft restart.",
            tool_context=ctx,
        )
    )
    assert first_req.status == "awaiting_customer_confirmation"
    cid = first_req.confirmation_id
    assert cid is not None

    # Turn 6: Even if specialist accidentally calls request_engineer_booking again on "yes please",
    # it MUST return the exact same confirmation_id (preserving created_turn_seq=5!) and NOT mint a duplicate.
    ctx.state["turn_seq"] = 6
    dup_req = EngineerBookingResult.model_validate(
        request_engineer_booking(
            customer_id="NC-100004",
            fault_code="TOTAL_LOSS_OF_SERVICE",
            slot_id="SLOT-NC15-20261222-AM",
            diagnostic_summary="Customer replied yes please.",
            tool_context=ctx,
        )
    )
    assert dup_req.status == "awaiting_customer_confirmation"
    assert dup_req.confirmation_id == cid
    assert len(list_pending_confirmations(customer_id="NC-100004")) == 1

    # list_engineer_slots while pending surfaces existing_booking + recovery_hint not to re-offer
    pending_slots = EngineerSlotsResult.model_validate(
        list_engineer_slots("NC-15", tool_context=ctx)
    )
    assert pending_slots.existing_booking is not None
    assert pending_slots.existing_booking["status"] == "awaiting_customer_confirmation"
    assert pending_slots.existing_booking["confirmation_id"] == cid
    assert pending_slots.recovery_hint is not None

    # Because created_turn_seq=5 was preserved, confirm_pending_action succeeds on Turn 6!
    confirmed = ConfirmPendingActionResult.model_validate(
        confirm_pending_action(cid, True, tool_context=ctx)
    )
    assert confirmed.status == "confirmed"
    assert confirmed.kind == "engineer_booking"

    # Turn 7 follow-up (e.g. 4G backup hub + accidental re-book or slot check):
    # request_engineer_booking returns already_booked; list_engineer_slots flags confirmed booking;
    # request_service_recovery is also idempotent.
    ctx.state["turn_seq"] = 7
    already = EngineerBookingResult.model_validate(
        request_engineer_booking(
            customer_id="NC-100004",
            fault_code="TOTAL_LOSS_OF_SERVICE",
            slot_id="SLOT-NC15-20261222-PM",
            diagnostic_summary="Accidental re-book attempt after confirmation.",
            tool_context=ctx,
        )
    )
    assert already.status == "already_booked"
    assert already.booking_id is not None
    assert already.slot_id == "SLOT-NC15-20261222-AM"
    assert already.recovery_hint is not None

    confirmed_slots = EngineerSlotsResult.model_validate(
        list_engineer_slots("NC-15", tool_context=ctx)
    )
    assert confirmed_slots.existing_booking is not None
    assert confirmed_slots.existing_booking["status"] == "confirmed"
    assert confirmed_slots.existing_booking["booking_id"] == already.booking_id

    hub1 = ServiceRecoveryResult.model_validate(
        request_service_recovery(
            "NC-100004",
            "temp_4g_backup_hub",
            "Loaner 4G hub while waiting for tomorrow AM engineer.",
            tool_context=ctx,
        )
    )
    hub2 = ServiceRecoveryResult.model_validate(
        request_service_recovery(
            "NC-100004",
            "temp_4g_backup_hub",
            "Duplicate call check.",
            tool_context=ctx,
        )
    )
    assert hub1.status == "confirmed"
    assert hub2.status == "confirmed"
    assert hub1.action_id == hub2.action_id
    assert len(list_active_service_actions("NC-100004")) == 2
