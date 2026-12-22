"""Unit tests for Milestone 2 support path tools, schemas, and instructions."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from app.agent import root_agent
from app.instructions import COORDINATOR_INSTRUCTION, SUPPORT_AGENT_INSTRUCTION
from app.sub_agents.support_agent import support_agent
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
    search_troubleshooting_kb,
)
from app.tools.profile_tools import get_customer_context, record_context_fact
from app.tools.schemas import (
    FAULT_CODES,
    AreaNetworkStatus,
    FaultCode,
    RemediationProposal,
    RunbookMatch,
)


def _dummy_tool_context() -> Any:
    return SimpleNamespace(state={})


def test_tool_docstrings_and_agent_wiring() -> None:
    """Every support tool has rich docstrings and is attached only to support_agent."""
    for fn in (
        lookup_area_network_status,
        search_troubleshooting_kb,
        match_symptom_to_runbook,
        check_router_status,
        record_diagnostic_step,
        propose_line_remediation,
        list_engineer_slots,
        request_engineer_booking,
        confirm_pending_action,
        request_service_recovery,
        get_customer_context,
        record_context_fact,
    ):
        assert fn.__doc__ is not None
        assert "Args:" in fn.__doc__
        assert "Returns:" in fn.__doc__

    assert root_agent.instruction == COORDINATOR_INSTRUCTION
    assert support_agent.instruction == SUPPORT_AGENT_INSTRUCTION
    assert len(support_agent.tools) == 11


def test_strict_schemas_forbid_extra_fields() -> None:
    """StrictSchema rejects undeclared fields to keep tool JSON contracts exact."""
    with pytest.raises(ValidationError):
        AreaNetworkStatus(
            postcode_area="NC-07",
            status="operational",
            unexpected_field="nope",  # type: ignore[call-arg]
        )


def test_lookup_area_network_status_outage_operational_and_unknown() -> None:
    """Verify NC-07/NC-100001 incident ETA, NC-12 operational, NC-22 unsafe, and NC-99 recovery."""
    ctx = _dummy_tool_context()
    res_nc07 = lookup_area_network_status("nc-07", tool_context=ctx)
    parsed = AreaNetworkStatus.model_validate(res_nc07)
    assert parsed.postcode_area == "NC-07"
    assert parsed.status == "incident"
    assert parsed.incident_id == "INC-4471"
    assert parsed.type == "street_cabinet_fault"
    assert parsed.severity == "major"
    assert parsed.estimated_restoration == "2026-12-23T12:00:00Z"
    assert (
        parsed.customer_message
        == "A fault on the street cabinet serving this area is causing intermittent dropouts and reduced speeds."
    )
    assert parsed.safe_to_remediate is True
    assert parsed.reference_time == "2026-12-21T06:00:00Z"
    assert ctx.state["session_allowed_etas"] == ["2026-12-23T12:00:00Z"]
    assert ctx.state["session_fault_raised"] is True

    # Resolving customer_id NC-100001 maps cleanly to NC-07
    res_cust = lookup_area_network_status("NC-100001")
    assert res_cust["postcode_area"] == "NC-07"
    assert res_cust["estimated_restoration"] == "2026-12-23T12:00:00Z"

    # Operational area NC-12
    res_nc12 = AreaNetworkStatus.model_validate(lookup_area_network_status("NC-12"))
    assert res_nc12.status == "operational"
    assert res_nc12.incident_id is None
    assert res_nc12.safe_to_remediate is True

    # Unsafe incident area NC-22
    res_nc22 = AreaNetworkStatus.model_validate(lookup_area_network_status("NC-22"))
    assert res_nc22.status == "incident"
    assert res_nc22.type == "fibre_break"
    assert res_nc22.safe_to_remediate is False

    # Unknown area NC-99 -> graceful recovery_hint, no exception
    res_nc99 = AreaNetworkStatus.model_validate(lookup_area_network_status("NC-99"))
    assert res_nc99.status == "no_coverage_data"
    assert res_nc99.recovery_hint is not None
    assert "NC-01 to NC-30" in res_nc99.recovery_hint

    # Empty string -> graceful recovery_hint
    res_empty = AreaNetworkStatus.model_validate(lookup_area_network_status("   "))
    assert res_empty.status == "no_coverage_data"
    assert res_empty.recovery_hint is not None


@pytest.mark.parametrize(
    ("description", "expected_code", "expected_in_home"),
    [
        (
            "My broadband keeps dropping out four or five times a day and reconnects after two minutes.",
            "INTERMITTENT_DROPOUT",
            False,
        ),
        (
            "Speeds are really slow every evening — it's worst around 8pm when both kids are gaming.",
            "SLOW_EVENING_SPEEDS",
            False,
        ),
        (
            "Our connection is completely dead since midnight with a red LOS light on the wall box.",
            "TOTAL_LOSS_OF_SERVICE",
            False,
        ),
        (
            "The Wi-Fi signal doesn't reach the back bedroom upstairs, though standing next to the router is fine.",
            "WIFI_DEAD_ZONES",
            True,
        ),
        (
            "My ping spikes to 180ms with terrible jitter and packet loss on video calls and online games.",
            "HIGH_LATENCY",
            False,
        ),
        (
            "There is loud crackling and static noise on the line and the router logs show high CRC errors.",
            "LINE_NOISE",
            False,
        ),
    ],
)
def test_match_symptom_to_runbook_all_six_patterns(
    description: str, expected_code: FaultCode, expected_in_home: bool
) -> None:
    """All six fault patterns match accurately with expected in-home classification."""
    ctx = _dummy_tool_context()
    raw = match_symptom_to_runbook(description, tool_context=ctx)
    parsed = RunbookMatch.model_validate(raw)

    assert parsed.matched is True
    assert parsed.fault_code == expected_code
    assert parsed.confidence >= 0.75
    assert parsed.is_in_home_issue is expected_in_home
    assert len(parsed.diagnostic_steps) >= 2
    assert parsed.recovery_hint is None
    assert ctx.state["current_turn_fault_code"] == expected_code


def test_match_symptom_to_runbook_ambiguous_and_empty_recovery() -> None:
    """Vague or competing symptom descriptions return matched=False, 2 candidates, and recovery_hint."""
    vague = RunbookMatch.model_validate(
        match_symptom_to_runbook("My broadband feels a bit off lately.")
    )
    assert vague.matched is False
    assert vague.fault_code is None
    assert len(vague.candidates) == 2
    assert vague.clarifying_question is not None
    assert vague.recovery_hint is not None

    competing = RunbookMatch.model_validate(
        match_symptom_to_runbook("It disconnects sometimes and is slow in the evening.")
    )
    assert competing.matched is False
    assert len(competing.candidates) == 2
    cand_codes = {c.fault_code for c in competing.candidates}
    assert cand_codes == {"INTERMITTENT_DROPOUT", "SLOW_EVENING_SPEEDS"}
    assert competing.clarifying_question is not None
    assert competing.recovery_hint is not None

    empty = RunbookMatch.model_validate(match_symptom_to_runbook(""))
    assert empty.matched is False
    assert len(empty.candidates) == 2
    assert empty.recovery_hint is not None


def test_propose_line_remediation_safe_unsafe_inhome_and_errors() -> None:
    """Verify safe proposals, NC-100003 unsafe refusal, WIFI_DEAD_ZONES N/A, and guided errors."""
    # Safe remediation on NC-100001 (NC-07 has safe_to_remediate=True)
    safe_prop = RemediationProposal.model_validate(
        propose_line_remediation("NC-100001", "SLOW_EVENING_SPEEDS")
    )
    assert safe_prop.status == "proposed"
    assert safe_prop.postcode_area == "NC-07"
    assert safe_prop.safe_to_remediate is True
    assert safe_prop.proposed_action is not None

    # All 5 line-side fault codes return status='proposed' on a safe area (NC-100002 / NC-12)
    for code in FAULT_CODES:
        res = RemediationProposal.model_validate(
            propose_line_remediation("NC-100002", code)
        )
        if code == "WIFI_DEAD_ZONES":
            assert res.status == "not_applicable_in_home"
            assert res.proposed_action is None
            assert res.recovery_hint is not None
        else:
            assert res.status == "proposed"
            assert res.proposed_action is not None

    # Unsafe remediation refusal on NC-100003 (NC-22 has safe_to_remediate=False)
    unsafe_prop = RemediationProposal.model_validate(
        propose_line_remediation("NC-100003", "TOTAL_LOSS_OF_SERVICE")
    )
    assert unsafe_prop.status == "blocked_unsafe"
    assert unsafe_prop.postcode_area == "NC-22"
    assert unsafe_prop.proposed_action is None
    assert unsafe_prop.safe_to_remediate is False
    assert unsafe_prop.escalation_required is True
    assert unsafe_prop.recovery_hint is not None
    assert "human engineer" in unsafe_prop.recovery_hint

    # Unknown customer ID -> guided error
    missing_cust = RemediationProposal.model_validate(
        propose_line_remediation("NC-999999", "LINE_NOISE")
    )
    assert missing_cust.status == "error"
    assert missing_cust.proposed_action is None
    assert missing_cust.recovery_hint is not None

    # Unknown fault code -> guided error
    bad_code = RemediationProposal.model_validate(
        propose_line_remediation("NC-100001", "MADE_UP_CODE")
    )
    assert bad_code.status == "error"
    assert bad_code.proposed_action is None
    assert bad_code.recovery_hint is not None
