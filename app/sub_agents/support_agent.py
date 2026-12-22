"""Support specialist sub-agent for Nimbus Connect residential broadband."""

from __future__ import annotations

from google.adk.agents import Agent
from google.adk.models import Gemini
from google.genai import types

from app.config import SPECIALIST_MODEL, THINKING_LEVEL
from app.instructions.specialists import SUPPORT_AGENT_INSTRUCTION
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
from app.tools.profile_tools import record_context_fact

support_agent = Agent(
    name="support_agent",
    description=(
        "Broadband support specialist for Nimbus Connect residential connectivity "
        "faults, symptoms, speed complaints, outages, Nimbus Hub 4 / Fibre ONT "
        "router diagnostics, KB/runbook lookup, safe line remediation proposals, "
        "and SOP-gated operator-approved engineer bookings."
    ),
    model=Gemini(
        model=SPECIALIST_MODEL,
        retry_options=types.HttpRetryOptions(attempts=3),
    ),
    generate_content_config=types.GenerateContentConfig(
        max_output_tokens=600,
        thinking_config=types.ThinkingConfig(
            thinking_level=THINKING_LEVEL,  # type: ignore[arg-type]
            include_thoughts=False,
        ),
    ),
    instruction=SUPPORT_AGENT_INSTRUCTION,
    tools=[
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
        record_context_fact,
    ],
)
