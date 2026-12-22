"""Strict Pydantic input/output schemas and closed vocabulary for Guardian tools.

Every specialist tool validates its inputs and serializes its return payload
through the Pydantic models in this module (`model_dump()`), guaranteeing
explicit JSON schemas and structured error recovery (`recovery_hint`) without
raising unhandled exceptions to the LLM.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# ---------------------------------------------------------------------------
# Closed Domain Vocabularies
# ---------------------------------------------------------------------------

FaultCode = Literal[
    "INTERMITTENT_DROPOUT",
    "SLOW_EVENING_SPEEDS",
    "TOTAL_LOSS_OF_SERVICE",
    "WIFI_DEAD_ZONES",
    "HIGH_LATENCY",
    "LINE_NOISE",
]

FAULT_CODES: tuple[FaultCode, ...] = (
    "INTERMITTENT_DROPOUT",
    "SLOW_EVENING_SPEEDS",
    "TOTAL_LOSS_OF_SERVICE",
    "WIFI_DEAD_ZONES",
    "HIGH_LATENCY",
    "LINE_NOISE",
)

FactKey = Literal[
    "works_from_home",
    "heavy_evening_use",
    "multiple_users",
    "has_children",
    "gaming_household",
    "streaming_heavy",
    "runs_business",
    "smart_home",
    "property_size",
    "dead_zones",
]

PropertySize = Literal["flat", "small_house", "large_house"]
DeadZones = Literal["none", "one_room", "multiple_rooms"]

FACT_VOCABULARY: dict[str, tuple[Any, ...]] = {
    "works_from_home": (True, False),
    "heavy_evening_use": (True, False),
    "multiple_users": (True, False),
    "has_children": (True, False),
    "gaming_household": (True, False),
    "streaming_heavy": (True, False),
    "runs_business": (True, False),
    "smart_home": (True, False),
    "property_size": ("flat", "small_house", "large_house"),
    "dead_zones": ("none", "one_room", "multiple_rooms"),
}

DERIVED_FLAGS: frozenset[str] = frozenset({"already_on_top_tier"})


class StrictSchema(BaseModel):
    """Base schema forbidding undeclared fields."""

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Knowledge Base & Runbook Citation Schemas
# ---------------------------------------------------------------------------


class KbCitation(StrictSchema):
    """Grounded citation pointing to an indexed KB, runbook, or SOP chunk."""

    doc_id: str = Field(
        ..., description="Document identifier (e.g. 'KB-001', 'RB-003', 'SOP-001')."
    )
    title: str = Field(..., description="Document title from frontmatter.")
    section: str = Field(..., description="Heading breadcrumb within the document.")
    score: float = Field(
        ..., ge=0.0, le=1.0, description="Normalized retrieval relevance score."
    )
    excerpt: str = Field(..., description="Grounded text excerpt from the section.")


class SearchTroubleshootingKbInput(StrictSchema):
    """Input schema for ``search_troubleshooting_kb``."""

    query: str = Field(
        ...,
        description="Natural-language troubleshooting, LED, reset, or SOP query.",
    )
    fault_code: str | None = Field(
        default=None,
        description="Optional fault code filter/boost (e.g. 'TOTAL_LOSS_OF_SERVICE').",
    )
    top_k: int = Field(
        default=3,
        ge=1,
        le=10,
        description="Maximum number of ranked KB citations to return (1-10).",
    )


class KbSearchResult(StrictSchema):
    """Structured result returned by ``search_troubleshooting_kb``."""

    status: Literal["ok", "no_relevant_doc", "error"] = Field(
        ..., description="Retrieval outcome status."
    )
    query: str = Field(..., description="Query string evaluated.")
    fault_code: str | None = Field(
        default=None, description="Normalized fault_code filter if provided."
    )
    citations: list[KbCitation] = Field(
        default_factory=list,
        description="Ranked citations matching the query above the relevance threshold.",
    )
    recovery_hint: str | None = Field(
        default=None,
        description="Actionable guidance when no KB chunk clears the relevance threshold.",
    )


# ---------------------------------------------------------------------------
# Section 5.1 — Network, Router, SOP & Engineer Booking Tool Schemas
# ---------------------------------------------------------------------------


class LookupAreaNetworkStatusInput(StrictSchema):
    """Input schema for ``lookup_area_network_status``."""

    postcode_area: str = Field(
        ...,
        description="Fictional Nimbus Connect postcode area code (format NC-01 to NC-30).",
    )


class AreaNetworkStatus(StrictSchema):
    """Structured network status result for a Nimbus Connect postcode area."""

    postcode_area: str = Field(
        ..., description="Normalized postcode area code queried (e.g. 'NC-07')."
    )
    status: Literal["operational", "incident", "no_coverage_data", "error"] = Field(
        ..., description="Area operational state or structured lookup failure code."
    )
    incident_id: str | None = Field(
        default=None,
        description="Active incident identifier (e.g. 'INC-4471') if present.",
    )
    type: str | None = Field(
        default=None,
        description="Incident category (e.g. 'street_cabinet_fault', 'fibre_break').",
    )
    severity: Literal["minor", "moderate", "major"] | None = Field(
        default=None, description="Incident severity level when status is 'incident'."
    )
    started_at: str | None = Field(
        default=None, description="ISO-8601 UTC timestamp when the incident began."
    )
    estimated_restoration: str | None = Field(
        default=None,
        description="ISO-8601 UTC estimated restoration timestamp from network telemetry.",
    )
    premises_affected: int | None = Field(
        default=None, ge=0, description="Number of premises affected by the incident."
    )
    customer_message: str | None = Field(
        default=None,
        description="Plain-language incident summary to quote verbatim to the customer.",
    )
    safe_to_remediate: bool | None = Field(
        default=None,
        description="Whether remote line remediation is safe in this postcode area.",
    )
    reference_time: str | None = Field(
        default=None,
        description="Dataset reference timestamp ('generated_at'), never wall-clock time.",
    )
    recovery_hint: str | None = Field(
        default=None,
        description="Actionable guidance for the agent when status is not operational/incident.",
    )


class MatchSymptomToRunbookInput(StrictSchema):
    """Input schema for ``match_symptom_to_runbook``."""

    symptom_description: str = Field(
        ...,
        description="Free-text description of the connectivity symptom reported by the customer.",
    )


class FaultCandidate(StrictSchema):
    """Candidate fault pattern returned when a symptom description is ambiguous."""

    fault_code: FaultCode = Field(..., description="Candidate fault pattern code.")
    confidence: float = Field(
        ..., ge=0.0, le=1.0, description="Relative match confidence for this candidate."
    )
    distinguishing_clue: str = Field(
        ..., description="What symptom detail distinguishes this fault pattern."
    )


class RunbookMatch(StrictSchema):
    """Result of mapping a customer's symptom description onto the six fault runbooks."""

    matched: bool = Field(
        ...,
        description="True when a single fault pattern matched with high confidence.",
    )
    fault_code: FaultCode | None = Field(
        default=None,
        description="Matched fault pattern code when matched is True; None if ambiguous.",
    )
    confidence: float = Field(
        ..., ge=0.0, le=1.0, description="Confidence score in [0.0, 1.0]."
    )
    is_in_home_issue: bool = Field(
        default=False,
        description="True when the fault is in-home Wi-Fi coverage rather than a line fault.",
    )
    diagnostic_steps: list[str] = Field(
        default_factory=list,
        description="Ordered diagnostic steps prescribed by the matched runbook.",
    )
    citations: list[KbCitation] = Field(
        default_factory=list,
        description="Grounded RB-00x / KB-00x citations backing the runbook diagnosis.",
    )
    candidates: list[FaultCandidate] = Field(
        default_factory=list,
        description="Top two candidate fault patterns when matched is False.",
    )
    clarifying_question: str | None = Field(
        default=None,
        description="Single discriminating question to distinguish top candidates when ambiguous.",
    )
    recovery_hint: str | None = Field(
        default=None,
        description="Actionable guidance when matched is False or input is invalid.",
    )


class ProposeLineRemediationInput(StrictSchema):
    """Input schema for ``propose_line_remediation``."""

    customer_id: str = Field(
        ..., description="Customer identifier (format NC-100001 to NC-100050)."
    )
    fault_code: str = Field(
        ..., description="Diagnosed fault pattern code from match_symptom_to_runbook."
    )


class RemediationProposal(StrictSchema):
    """Proposal-only line remediation result (never mutates live network state)."""

    customer_id: str = Field(..., description="Normalized customer identifier.")
    postcode_area: str | None = Field(
        default=None, description="Customer's postcode area if account was found."
    )
    fault_code: str = Field(..., description="Fault code evaluated.")
    status: Literal["proposed", "blocked_unsafe", "not_applicable_in_home", "error"] = (
        Field(..., description="Outcome status of the remediation check.")
    )
    rule_id: str | None = Field(
        default=None,
        description="SOP rule governing this decision (e.g. 'SOP-R2' or 'SOP-R5').",
    )
    proposed_action: str | None = Field(
        default=None,
        description="Recommended remote action to propose (never applied automatically).",
    )
    expected_effect: str | None = Field(
        default=None,
        description="Expected technical effect if an operator executes the proposal.",
    )
    is_disruptive: bool = Field(
        default=False,
        description="True if executing the proposal briefly interrupts the connection.",
    )
    safe_to_remediate: bool | None = Field(
        default=None,
        description="Area-level safety flag from network status.",
    )
    escalation_required: bool = Field(
        default=False,
        description="True when human engineer escalation is required.",
    )
    citations: list[KbCitation] = Field(
        default_factory=list,
        description="Grounded RB-00x / SOP citations backing the remediation decision.",
    )
    recovery_hint: str | None = Field(
        default=None,
        description="Actionable instruction when remediation is blocked, N/A, or errored.",
    )


class CheckRouterStatusInput(StrictSchema):
    """Input schema for ``check_router_status``."""

    customer_id: str = Field(
        ..., description="Customer account identifier (format NC-100001 to NC-100050)."
    )


class RouterStatusResult(StrictSchema):
    """Synthetic Nimbus Hub 4 & Fibre ONT telemetry result with SOP-R1/R3 gating."""

    status: Literal["ok", "prerequisites_not_met", "not_found", "error"] = Field(
        ..., description="Lookup status or SOP prerequisite block."
    )
    customer_id: str = Field(..., description="Normalized customer identifier.")
    postcode_area: str | None = Field(
        default=None, description="Customer's registered postcode area."
    )
    model: str | None = Field(
        default=None, description="Customer router hardware model ('Nimbus Hub 4')."
    )
    online: bool | None = Field(
        default=None, description="Whether the Nimbus Hub 4 WAN session is online."
    )
    wan_link: Literal["up", "down", "degraded"] | None = Field(
        default=None, description="WAN physical/logical link state."
    )
    led_state: str | None = Field(
        default=None, description="Front-panel Nimbus Hub 4 LED state code."
    )
    ont_los_led: Literal["off", "flashing_red", "solid_red"] | None = Field(
        default=None, description="Nimbus Fibre ONT optical Loss-of-Signal LED state."
    )
    uptime_hours: int | None = Field(
        default=None, ge=0, description="Hours since last WAN sync/boot."
    )
    firmware_updating: bool | None = Field(
        default=None,
        description="True when firmware installation is active (flashing white LED).",
    )
    last_reboot_at: str | None = Field(
        default=None, description="ISO-8601 UTC timestamp of most recent reboot."
    )
    interpretation: str | None = Field(
        default=None, description="KB-001 grounded summary of LED and link telemetry."
    )
    rule_id: str | None = Field(
        default=None, description="Governing SOP rule ID ('SOP-R1' or 'SOP-R3')."
    )
    sop_warning: str | None = Field(
        default=None,
        description="Warning populated if called statelessly without session outage check.",
    )
    citations: list[KbCitation] = Field(
        default_factory=list,
        description="KB-001 citations explaining the observed LED states.",
    )
    recovery_hint: str | None = Field(
        default=None,
        description="Actionable next step when blocked by SOP-R1 or account missing.",
    )


class RecordDiagnosticStepInput(StrictSchema):
    """Input schema for ``record_diagnostic_step``."""

    customer_id: str = Field(
        ..., description="Customer account identifier (format NC-100001 to NC-100050)."
    )
    step: str = Field(
        ...,
        description="Diagnostic step name: 'soft_restart', 'factory_reset', or 'wired_check'.",
    )
    outcome: str = Field(
        ...,
        description="Step outcome: 'resolved', 'unresolved', or 'skipped_unsafe'.",
    )
    notes: str = Field(
        default="",
        max_length=500,
        description="Optional concise diagnostic observation notes.",
    )


class DiagnosticStepResult(StrictSchema):
    """Result of validating and recording a customer troubleshooting step (`SOP-R1`/`R4`)."""

    status: Literal[
        "recorded", "prerequisites_not_met", "invalid_input", "not_found", "error"
    ] = Field(..., description="Whether the step was recorded or blocked by SOP.")
    customer_id: str = Field(..., description="Normalized customer identifier.")
    step: str = Field(..., description="Normalized diagnostic step name.")
    outcome: str = Field(..., description="Normalized diagnostic step outcome.")
    rule_id: str | None = Field(
        default=None, description="Governing SOP rule ID ('SOP-R1' or 'SOP-R4')."
    )
    missing_prerequisites: list[str] = Field(
        default_factory=list,
        description="Missing prerequisites when status is 'prerequisites_not_met'.",
    )
    customer_warning: str | None = Field(
        default=None,
        description="Mandatory customer-facing warning (e.g. wiped Wi-Fi settings on factory reset).",
    )
    sop_checklist: dict[str, bool] = Field(
        default_factory=dict,
        description="Updated boolean SOP checklist state after recording.",
    )
    citations: list[KbCitation] = Field(
        default_factory=list,
        description="KB-002 citations backing restart / factory-reset rules.",
    )
    recovery_hint: str | None = Field(
        default=None,
        description="Actionable recovery advice when blocked or invalid.",
    )


class EngineerSlot(StrictSchema):
    """Single 5-hour AM or PM residential engineer appointment window."""

    slot_id: str = Field(..., description="Unique deterministic slot identifier.")
    postcode_area: str = Field(..., description="Postcode area served by this slot.")
    date: str = Field(..., description="ISO-8601 calendar date (YYYY-MM-DD).")
    window: Literal["AM", "PM"] = Field(..., description="Arrival window code.")
    start_time: str = Field(
        ..., description="Window start local time ('08:00' or '13:00')."
    )
    end_time: str = Field(
        ..., description="Window end local time ('13:00' or '18:00')."
    )
    available: bool = Field(..., description="Whether the slot is open for booking.")


class ListEngineerSlotsInput(StrictSchema):
    """Input schema for ``list_engineer_slots``."""

    postcode_area: str = Field(
        ...,
        description="Postcode area code (NC-01..NC-30) or registered customer ID.",
    )


class EngineerSlotsResult(StrictSchema):
    """Available AM/PM engineer appointment windows and `KB-003` prep checklist."""

    status: Literal["ok", "no_coverage_data", "error"] = Field(
        ..., description="Slot lookup status."
    )
    postcode_area: str = Field(..., description="Normalized postcode area.")
    slots: list[EngineerSlot] = Field(
        default_factory=list,
        description="Available AM (08:00-13:00) and PM (13:00-18:00) windows.",
    )
    existing_booking: dict[str, Any] | None = Field(
        default=None,
        description="Populated when an engineer booking is already pending or confirmed for the customer.",
    )
    prep_checklist: list[str] = Field(
        default_factory=list,
        description="KB-003 customer preparation requirements prior to arrival.",
    )
    citations: list[KbCitation] = Field(
        default_factory=list, description="KB-003 citations for engineer visit policy."
    )
    recovery_hint: str | None = Field(
        default=None,
        description="Guidance if postcode area is unknown or booking already exists.",
    )


class RequestEngineerBookingInput(StrictSchema):
    """Input schema for ``request_engineer_booking``."""

    customer_id: str = Field(
        ..., description="Customer account identifier (format NC-100001 to NC-100050)."
    )
    fault_code: str = Field(
        ..., description="Diagnosed line fault code (must not be WIFI_DEAD_ZONES)."
    )
    slot_id: str = Field(
        ..., description="Selected available slot_id from list_engineer_slots."
    )
    diagnostic_summary: str = Field(
        ...,
        min_length=5,
        max_length=1000,
        description="Concise summary of outage check, router LEDs, and unresolved soft restart.",
    )


class EngineerBookingResult(StrictSchema):
    """SOP-R6 gated, idempotent two-step customer-confirmation engineer booking result."""

    status: Literal[
        "awaiting_customer_confirmation",
        "already_booked",
        "prerequisites_not_met",
        "invalid_slot",
        "not_found",
        "error",
    ] = Field(
        ...,
        description="Step-1 gate outcome; 'already_booked' if already confirmed; otherwise requires confirm_pending_action.",
    )
    confirmation_id: str | None = Field(
        default=None,
        description="Pending confirmation ID when status is 'awaiting_customer_confirmation'.",
    )
    booking_id: str | None = Field(
        default=None,
        description="Confirmed booking ID when status is 'already_booked'.",
    )
    kind: Literal["engineer_booking"] = Field(
        default="engineer_booking", description="Pending confirmation kind."
    )
    customer_id: str = Field(..., description="Normalized customer identifier.")
    postcode_area: str | None = Field(
        default=None, description="Customer's registered postcode area."
    )
    fault_code: str = Field(..., description="Normalized fault code.")
    slot_id: str = Field(..., description="Requested engineer appointment slot ID.")
    slot_window: str | None = Field(
        default=None, description="Human-readable date and AM/PM window when valid."
    )
    diagnostic_summary: str = Field(
        ...,
        description="Diagnostic evidence attached for the approving human operator.",
    )
    rule_id: str = Field(..., description="Governing SOP rule ID ('SOP-R1'..'SOP-R6').")
    missing_prerequisites: list[str] = Field(
        default_factory=list,
        description="Missing prerequisites when status is 'prerequisites_not_met'.",
    )
    prep_checklist: list[str] = Field(
        default_factory=list,
        description="KB-003 customer preparation checklist when queued for approval.",
    )
    citations: list[KbCitation] = Field(
        default_factory=list, description="KB-003 and SOP-001 citations."
    )
    recovery_hint: str | None = Field(
        default=None,
        description="Actionable guidance when prerequisites are missing or slot invalid.",
    )


# ---------------------------------------------------------------------------
# Section 5.2 — Customer Context & Memory Tool Schemas
# ---------------------------------------------------------------------------


class ContextFactItem(StrictSchema):
    """Single durable or session-scoped customer usage fact with provenance."""

    key: FactKey = Field(..., description="Closed-vocabulary usage fact key.")
    value: bool | str = Field(..., description="Canonical boolean or enum fact value.")
    source_quote: str = Field(
        ..., description="PII-redacted short customer quote supporting this fact."
    )
    captured_at: str = Field(
        ..., description="ISO-8601 UTC timestamp when the fact was captured."
    )
    confidence: float = Field(
        ..., ge=0.0, le=1.0, description="Confidence score in [0.0, 1.0]."
    )
    source_layer: Literal["session", "durable"] = Field(
        ...,
        description="Whether the fact came from current-session working context or durable profile.",
    )


class GetCustomerContextInput(StrictSchema):
    """Input schema for ``get_customer_context``."""

    customer_id: str = Field(
        ..., description="Customer account identifier (format NC-100001 to NC-100050)."
    )


class CustomerContext(StrictSchema):
    """Merged customer profile + session working context (never includes raw PII)."""

    status: Literal["ok", "not_found", "error"] = Field(
        ..., description="Lookup outcome status."
    )
    customer_id: str = Field(..., description="Normalized customer identifier.")
    display_name: str | None = Field(default=None, description="Customer display name.")
    postcode_area: str | None = Field(
        default=None, description="Registered 2-digit postcode area (NC-01..NC-30)."
    )
    plan: dict[str, Any] | None = Field(
        default=None, description="Current broadband plan tier metadata."
    )
    contract_end_date: str | None = Field(
        default=None, description="ISO-8601 contract end date (YYYY-MM-DD)."
    )
    days_until_contract_end: int | None = Field(
        default=None,
        description="Days remaining until contract end relative to dataset generated_at.",
    )
    open_fault: dict[str, Any] | None = Field(
        default=None, description="Current unresolved fault record, or None if clean."
    )
    marketing_consent: bool | None = Field(
        default=None,
        description="Whether customer opted in to commercial offer recommendations.",
    )
    derived_flags: dict[str, bool] = Field(
        default_factory=dict,
        description="Computed account flags (e.g. 'already_on_top_tier').",
    )
    requested_offer_ids: list[str] = Field(
        default_factory=list,
        description="Offer IDs already requested, approved, or noted for this customer.",
    )
    facts: list[ContextFactItem] = Field(
        default_factory=list,
        description="Merged durable + session usage facts (session wins on conflict).",
    )
    recovery_hint: str | None = Field(
        default=None,
        description="Actionable guidance when customer_id is not found or errored.",
    )


class RecordContextFactInput(StrictSchema):
    """Input schema for ``record_context_fact``."""

    customer_id: str = Field(
        ..., description="Customer account identifier (format NC-100001 to NC-100050)."
    )
    fact_key: str = Field(
        ..., description="Closed-vocabulary fact key (one of the 10 allowed keys)."
    )
    fact_value: str = Field(
        ...,
        description="String value: 'true'/'false' for booleans or allowed enum value.",
    )
    source_quote: str = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Short customer quote supporting this fact (PII is scrubbed automatically).",
    )


class FactRecordResult(StrictSchema):
    """Result of synchronously recording a usage fact into session working context."""

    status: Literal["recorded", "rejected", "not_found", "error"] = Field(
        ..., description="Outcome of fact validation and working-context write."
    )
    customer_id: str = Field(..., description="Normalized customer identifier.")
    fact: ContextFactItem | None = Field(
        default=None,
        description="Validated, PII-scrubbed fact entry when status is 'recorded'.",
    )
    recovery_hint: str | None = Field(
        default=None,
        description="Guidance listing valid keys/values when status is 'rejected' or 'not_found'.",
    )


# ---------------------------------------------------------------------------
# Service Rescue (Rule A, on support_agent) & Section 5.3 Offer Tool Schemas
# ---------------------------------------------------------------------------


class RequestServiceRecoveryInput(StrictSchema):
    """Input schema for ``request_service_recovery``."""

    customer_id: str = Field(
        ..., description="Customer account identifier (format NC-100001 to NC-100050)."
    )
    option_id: str = Field(
        ...,
        description="Service continuity option identifier (supported: 'temp_4g_backup_hub').",
    )
    reason: str = Field(
        ...,
        min_length=5,
        max_length=500,
        description="Short reason linking the unresolved fault/outage to temporary continuity need.",
    )


class ServiceRecoveryResult(StrictSchema):
    """Result of authorizing a free temporary Service Rescue loaner (`temp_4g_backup_hub`)."""

    status: Literal[
        "confirmed",
        "not_eligible",
        "invalid_option",
        "not_found",
        "error",
    ] = Field(..., description="Eligibility and direct agent-authorization outcome.")
    action_id: str | None = Field(
        default=None, description="Recorded active service action ID when confirmed."
    )
    kind: Literal["service_recovery"] = Field(
        default="service_recovery", description="Service action kind."
    )
    customer_id: str = Field(..., description="Normalized customer identifier.")
    option_id: str = Field(..., description="Requested continuity option ID.")
    option_name: str | None = Field(
        default=None, description="Display name ('Nimbus 4G Backup Mini-Hub')."
    )
    cost_gbp: float = Field(
        default=0.0,
        description="Always 0.0 for free temporary service continuity loaner.",
    )
    reason: str = Field(..., description="Reason attached for the approving operator.")
    recovery_hint: str | None = Field(
        default=None,
        description="Actionable guidance when customer is not eligible or option is invalid.",
    )


class FactProvenance(StrictSchema):
    """Fact provenance attached to each matched offer."""

    key: str = Field(..., description="Matched fact key.")
    value: Any = Field(..., description="Matched fact value.")
    source_quote: str = Field(..., description="PII-redacted customer quote.")
    captured_at: str = Field(..., description="ISO-8601 UTC capture timestamp.")


class MatchedOfferItem(StrictSchema):
    """One eligible offer ranked deterministically by ``find_matching_offers``."""

    offer_id: str = Field(..., description="Catalogue offer identifier.")
    name: str = Field(..., description="Customer-facing offer name.")
    description: str = Field(..., description="Offer summary.")
    monthly_cost_gbp: float = Field(
        ...,
        description="Monthly cost change in GBP (negative for discounts, 0.0 for free).",
    )
    requires_approval: bool = Field(
        ..., description="Whether catalogue requires human approval."
    )
    boost_count: int = Field(
        default=0, ge=0, description="Count of matched boosted_by_facts predicates."
    )
    matched_facts: list[str] = Field(
        default_factory=list,
        description="Matched fact descriptors (e.g. 'works_from_home=True').",
    )
    fact_provenance: list[FactProvenance] = Field(
        default_factory=list,
        description="Full source_quote provenance for each matched fact.",
    )


class FindMatchingOffersInput(StrictSchema):
    """Input schema for ``find_matching_offers``."""

    customer_id: str = Field(
        ..., description="Customer account identifier (format NC-100001 to NC-100050)."
    )
    current_turn_fault_code: str | None = Field(
        default=None,
        description="Optional fault code raised in the current conversation for relevance ranking.",
    )


class OfferMatchResult(StrictSchema):
    """Deterministically ranked eligible offers for a customer."""

    status: Literal["ok", "not_found", "error"] = Field(
        ..., description="Lookup outcome status."
    )
    customer_id: str = Field(..., description="Normalized customer identifier.")
    offers: list[MatchedOfferItem] = Field(
        default_factory=list,
        description="Eligible offers ranked deterministically (excluding already requested offers).",
    )
    excluded_already_requested: list[str] = Field(
        default_factory=list,
        description="Offer IDs omitted because they were already requested/approved/noted.",
    )
    recovery_hint: str | None = Field(
        default=None, description="Guidance if customer not found or no offers match."
    )


class IdentifyContextGapInput(StrictSchema):
    """Input schema for ``identify_context_gap``."""

    customer_id: str = Field(
        ..., description="Customer account identifier (format NC-100001 to NC-100050)."
    )


class ContextGapResult(StrictSchema):
    """Result of simulating unknown vocabulary keys to find at most one tie-breaking question."""

    status: Literal["ok", "not_found", "error"] = Field(
        ..., description="Gap analysis status."
    )
    customer_id: str = Field(..., description="Normalized customer identifier.")
    gap_found: bool = Field(
        ...,
        description="True iff a single unknown fact would flip the #1 ranked offer.",
    )
    fact_key: FactKey | None = Field(
        default=None,
        description="Highest-value missing fact key (alphabetical tie-break).",
    )
    suggested_question: str | None = Field(
        default=None,
        description="Natural one-sentence usage question to ask the customer.",
    )
    reason: str | None = Field(
        default=None,
        description="Explanation when gap_found is False (e.g. 'gap_question_budget_exhausted').",
    )
    recovery_hint: str | None = Field(
        default=None, description="Actionable guidance on error or budget exhaustion."
    )


class RequestOfferApprovalInput(StrictSchema):
    """Input schema for ``request_offer_approval``."""

    customer_id: str = Field(
        ..., description="Customer account identifier (format NC-100001 to NC-100050)."
    )
    offer_id: str = Field(
        ..., description="Eligible offer_id from find_matching_offers."
    )
    reason: str = Field(
        ...,
        min_length=5,
        max_length=500,
        description="Grounded reason citing matched customer facts and customer confirmation.",
    )


class OfferApprovalResult(StrictSchema):
    """Two-step customer-confirmation HITL result for a commercial offer or free add-on."""

    status: Literal[
        "awaiting_customer_confirmation",
        "no_approval_required",
        "not_eligible",
        "not_found",
        "error",
    ] = Field(
        ...,
        description="Step-1 gate outcome; paid/discount offers require Step-2 confirm_pending_action.",
    )
    confirmation_id: str | None = Field(
        default=None,
        description="Pending confirmation ID when status is 'awaiting_customer_confirmation'.",
    )
    kind: Literal["offer"] = Field(
        default="offer", description="Pending confirmation kind."
    )
    customer_id: str = Field(..., description="Normalized customer identifier.")
    offer_id: str = Field(..., description="Requested offer identifier.")
    offer_name: str | None = Field(default=None, description="Offer display name.")
    monthly_cost_gbp: float | None = Field(
        default=None, description="Monthly cost change in GBP."
    )
    reason: str = Field(..., description="Reason citing matched customer facts.")
    matched_facts: list[str] = Field(
        default_factory=list, description="Matched customer facts supporting the offer."
    )
    recovery_hint: str | None = Field(
        default=None,
        description="Guidance if offer is unknown or customer not eligible.",
    )


class ConfirmPendingActionInput(StrictSchema):
    """Input schema for ``confirm_pending_action`` (Step 2 of customer-confirmation HITL)."""

    confirmation_id: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="Pending confirmation_id from Step 1.",
    )
    confirmed: bool = Field(
        ...,
        description="True when the customer explicitly confirmed; False to cancel/decline.",
    )


class ConfirmPendingActionResult(StrictSchema):
    """Result of Step-2 customer confirmation (`confirm_pending_action`)."""

    status: Literal[
        "confirmed",
        "declined",
        "same_turn_blocked",
        "already_resolved",
        "not_found",
        "error",
    ] = Field(..., description="Commit or block status of the two-step HITL gate.")
    confirmation_id: str = Field(..., description="Confirmation identifier evaluated.")
    kind: Literal["offer", "engineer_booking"] | None = Field(
        default=None, description="Kind of pending action."
    )
    customer_id: str | None = Field(default=None, description="Customer identifier.")
    title: str | None = Field(
        default=None, description="Offer name or engineer visit summary."
    )
    slot_window: str | None = Field(
        default=None,
        description="Confirmed engineer appointment window if applicable.",
    )
    monthly_cost_gbp: float | None = Field(
        default=None, description="Confirmed monthly cost change if offer."
    )
    recovery_hint: str | None = Field(
        default=None,
        description="Guidance when blocked (e.g. same_turn_blocked) or not found.",
    )
