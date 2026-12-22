"""Offers specialist sub-agent for Nimbus Connect (gated by `service_state_gate`)."""

from __future__ import annotations

from google.adk.agents import Agent
from google.adk.models import Gemini
from google.genai import types

from app.config import SPECIALIST_MODEL, THINKING_LEVEL
from app.instructions.specialists import OFFERS_AGENT_INSTRUCTION
from app.plugins.service_state_gate import service_state_gate_before_agent
from app.tools.network_tools import confirm_pending_action
from app.tools.offer_tools import (
    find_matching_offers,
    identify_context_gap,
    request_offer_approval,
)
from app.tools.profile_tools import get_customer_context, record_context_fact

offers_agent = Agent(
    name="offers_agent",
    description=(
        "Commercial offers specialist for Nimbus Connect residential broadband "
        "upgrades, add-ons, and early renewal discounts. Strictly gated by "
        "service_state_gate (only permitted in COMMERCIAL MODE)."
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
    instruction=OFFERS_AGENT_INSTRUCTION,
    tools=[
        get_customer_context,
        record_context_fact,
        find_matching_offers,
        identify_context_gap,
        request_offer_approval,
        confirm_pending_action,
    ],
    before_agent_callback=service_state_gate_before_agent,
)
