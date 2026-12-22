"""Bounded network diagnostic, KB RAG, router telemetry, SOP, and HITL booking tools.

All functions validate inputs and outputs against ``app.tools.schemas`` Pydantic
models, return ``model_dump()`` dicts for clean ADK JSON serialization, ground
procedures in ``app.knowledge.runbook_retriever``, enforce ``SOP-R1``..``SOP-R6``
via ``app.plugins.troubleshooting_sop``, and never raise unhandled exceptions.
"""

from __future__ import annotations

import functools
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from google.adk.tools import ToolContext
from pydantic import ValidationError

from app.config import DATA_DIR
from app.knowledge.runbook_retriever import RetrievedChunk, get_default_retriever
from app.memory.profile_store import get_profile_store
from app.memory.working_context import mark_session_fault_resolved
from app.plugins.troubleshooting_sop import (
    ENGINEER_PREP_CHECKLIST,
    FACTORY_RESET_WARNING,
    VALID_DIAGNOSTIC_OUTCOMES,
    VALID_DIAGNOSTIC_STEPS,
    ActiveServiceAction,
    PendingConfirmationRecord,
    enqueue_confirmation,
    get_confirmed_engineer_booking,
    get_or_init_sop_state,
    get_pending_engineer_booking,
    get_sop_checklist,
    list_active_service_actions,
    list_pending_confirmations,
    new_confirmation_id,
    record_active_service_action,
    record_outage_check_in_state,
    record_router_check_in_state,
    resolve_confirmation,
    utc_now_iso,
    validate_and_record_diagnostic_step,
    validate_engineer_booking,
    validate_router_check,
)
from app.tools.schemas import (
    FAULT_CODES,
    AreaNetworkStatus,
    CheckRouterStatusInput,
    ConfirmPendingActionInput,
    ConfirmPendingActionResult,
    DiagnosticStepResult,
    EngineerBookingResult,
    EngineerSlot,
    EngineerSlotsResult,
    FaultCandidate,
    FaultCode,
    KbCitation,
    KbSearchResult,
    ListEngineerSlotsInput,
    LookupAreaNetworkStatusInput,
    MatchSymptomToRunbookInput,
    ProposeLineRemediationInput,
    RecordDiagnosticStepInput,
    RemediationProposal,
    RequestEngineerBookingInput,
    RequestServiceRecoveryInput,
    RouterStatusResult,
    RunbookMatch,
    SearchTroubleshootingKbInput,
    ServiceRecoveryResult,
)

logger = logging.getLogger(__name__)

_POSTCODE_AREA_RE = re.compile(r"^NC-\d{2}$")
_CUSTOMER_ID_RE = re.compile(r"^NC-\d{6}$")

_UNKNOWN_AREA_HINT = (
    "No status data for this area. Ask the customer to confirm their postcode "
    "area (format NC-01 to NC-30), or continue the diagnosis without area context."
)
_AMBIGUOUS_SYMPTOM_HINT = (
    "Ask one clarifying question to distinguish these two candidate fault patterns."
)
_NO_RELEVANT_KB_HINT = (
    "No Nimbus Connect troubleshooting guide matched this query above the relevance "
    "threshold. Do NOT invent router LED meanings or reset procedures; state plainly "
    "what is not covered or refine the search terms."
)


@functools.lru_cache(maxsize=4)
def _load_network_status(path: Path | None = None) -> dict[str, Any]:
    target = path or (DATA_DIR / "network_status.json")
    return json.loads(target.read_text(encoding="utf-8"))


@functools.lru_cache(maxsize=4)
def _load_customers_by_id(path: Path | None = None) -> dict[str, dict[str, Any]]:
    target = path or (DATA_DIR / "customers.json")
    doc = json.loads(target.read_text(encoding="utf-8"))
    return {c["customer_id"]: c for c in doc.get("customers", [])}


@functools.lru_cache(maxsize=4)
def _load_engineer_slots(path: Path | None = None) -> list[dict[str, Any]]:
    target = path or (DATA_DIR / "engineer_slots.json")
    doc = json.loads(target.read_text(encoding="utf-8"))
    return list(doc.get("slots", []))


def _chunks_to_citations(chunks: list[RetrievedChunk]) -> list[KbCitation]:
    return [
        KbCitation(
            doc_id=ch.doc_id,
            title=ch.title,
            section=ch.section,
            score=ch.score,
            excerpt=ch.excerpt,
        )
        for ch in chunks
    ]


def _retrieve_citations_safe(
    query: str, *, fault_code: str | None = None, top_k: int = 2
) -> list[KbCitation]:
    try:
        chunks = get_default_retriever().search(
            query, fault_code=fault_code, top_k=top_k
        )
        return _chunks_to_citations(chunks)
    except Exception:
        logger.warning("KB citation lookup failed for query=%r", query, exc_info=True)
        return []


@dataclass(frozen=True)
class _RunbookEntry:
    fault_code: FaultCode
    runbook_doc_id: str
    is_in_home_issue: bool
    strong_phrases: tuple[str, ...]
    weak_phrases: tuple[str, ...]
    distinguishing_clue: str
    diagnostic_steps: tuple[str, ...]


_RUNBOOK_ENTRIES: tuple[_RunbookEntry, ...] = (
    _RunbookEntry(
        fault_code="INTERMITTENT_DROPOUT",
        runbook_doc_id="RB-001",
        is_in_home_issue=False,
        strong_phrases=(
            "intermittent dropout",
            "intermittent dropouts",
            "drops out",
            "dropping out",
            "keeps dropping",
            "keeps disconnecting",
            "cuts out",
            "cutting out",
            "drops and reconnects",
            "disconnects randomly",
            "disconnects sometimes",
            "sometimes disconnects",
            "loses connection briefly",
            "loses sync",
            "flapping",
            "random drops",
            "drops several times",
        ),
        weak_phrases=(
            "intermittent",
            "disconnects",
            "disconnecting",
            "on and off",
            "reconnects",
            "unstable connection",
        ),
        distinguishing_clue=(
            "The whole broadband line briefly loses sync and reconnects multiple times."
        ),
        diagnostic_steps=(
            "SOP-R1: Check postcode area status first via lookup_area_network_status.",
            "SOP-R3: Check Nimbus Hub 4 and Fibre ONT telemetry via check_router_status and confirm whether Broadband LED changes colour during drops (KB-001).",
            "SOP-R4: Verify power/WAN Ethernet seating and, if firmware_updating is false and no area outage applies, run a 30-second soft restart (KB-002).",
        ),
    ),
    _RunbookEntry(
        fault_code="SLOW_EVENING_SPEEDS",
        runbook_doc_id="RB-002",
        is_in_home_issue=False,
        strong_phrases=(
            "slow evening",
            "slow in the evening",
            "slow every evening",
            "slower in the evening",
            "evening speeds",
            "slow at night",
            "every night",
            "around 8pm",
            "around 7pm",
            "around 9pm",
            "after 6pm",
            "after 7pm",
            "peak hours",
            "peak time",
            "evening congestion",
            "worst around 8pm",
            "worst in the evening",
            "buffering every evening",
            "crawls in the evening",
        ),
        weak_phrases=(
            "evening",
            "8pm",
            "9pm",
            "slow speeds",
            "reduced speeds",
            "buffering at night",
        ),
        distinguishing_clue=(
            "Throughput drops noticeably during evening peak hours (roughly 18:00-23:00) "
            "while staying normal earlier in the day."
        ),
        diagnostic_steps=(
            "SOP-R1: Check local postcode area status for street-cabinet or peak-hour aggregation incidents.",
            "SOP-R3: Check Nimbus Hub 4 WAN link state via check_router_status and compare wired Gigabit Ethernet (LAN 1-4) against 2.4 GHz Wi-Fi (KB-001).",
            "Rule out concurrent evening cloud backups or heavy uploads saturating upstream bandwidth (RB-002).",
        ),
    ),
    _RunbookEntry(
        fault_code="TOTAL_LOSS_OF_SERVICE",
        runbook_doc_id="RB-003",
        is_in_home_issue=False,
        strong_phrases=(
            "total loss",
            "completely dead",
            "completely down",
            "no internet at all",
            "no connection at all",
            "no broadband at all",
            "red los",
            "los light",
            "red light on",
            "completely offline",
            "nothing works at all",
            "dead since",
            "down since",
            "lost all service",
            "lost all connection",
            "complete outage",
        ),
        weak_phrases=(
            "no internet",
            "no service",
            "offline",
            "completely out",
            "dead line",
            "red light",
        ),
        distinguishing_clue=(
            "The connection is continuously offline with zero connectivity and alarm LEDs "
            "on the Nimbus Fibre ONT or Nimbus Hub 4."
        ),
        diagnostic_steps=(
            "SOP-R1 / SOP-R2: Check area network status and safe_to_remediate before touching premises hardware.",
            "SOP-R3: When area is operational, run check_router_status to inspect Nimbus Hub 4 Broadband LED and Nimbus Fibre ONT LOS LED (KB-001).",
            "SOP-R4 / SOP-R6: Guide an ordered 30-second ONT + Hub 4 soft restart (KB-002 Section B); if unresolved in a clean area, offer SOP-R6 engineer booking (KB-003).",
        ),
    ),
    _RunbookEntry(
        fault_code="WIFI_DEAD_ZONES",
        runbook_doc_id="RB-004",
        is_in_home_issue=True,
        strong_phrases=(
            "dead zone",
            "dead zones",
            "weak signal",
            "weak wifi",
            "weak wi-fi",
            "poor wifi",
            "poor wi-fi",
            "doesn't reach",
            "does not reach",
            "signal in the bedroom",
            "back bedroom",
            "upstairs bedroom",
            "garden office",
            "loft conversion",
            "loft has no wi-fi",
            "no wi-fi",
            "no wifi",
            "fine next to the router",
            "next to the router",
            "wired is fine",
            "ethernet is fine",
            "ethernet works fine",
            "one room has",
            "other rooms",
            "far from the router",
        ),
        weak_phrases=(
            "upstairs",
            "wifi coverage",
            "wi-fi coverage",
            "signal drops in",
            "thick walls",
            "in one room",
        ),
        distinguishing_clue=(
            "Devices near the Nimbus Hub 4 or on Ethernet work normally, while specific "
            "rooms have weak or missing wireless signal."
        ),
        diagnostic_steps=(
            "SOP-R1 / SOP-R3: Confirm area status is clean and Nimbus Hub 4 WAN link is up via check_router_status.",
            "Compare signal and speed beside the Nimbus Hub 4 versus the affected room (KB-001 Step 2).",
            "SOP-R5: Recommend upright, elevated, central Nimbus Hub 4 placement clear of masonry/metal obstructions (RB-004); never propose line resets or engineer visits.",
        ),
    ),
    _RunbookEntry(
        fault_code="HIGH_LATENCY",
        runbook_doc_id="RB-005",
        is_in_home_issue=False,
        strong_phrases=(
            "high latency",
            "high ping",
            "ping spikes",
            "ping spike",
            "lag spikes",
            "gaming lag",
            "packet loss",
            "bad jitter",
            "high jitter",
            "rubberbanding",
            "rubber-banding",
            "200ms",
            "180ms",
            "150ms",
            "voice delay",
            "calls freezing",
            "video calls lag",
        ),
        weak_phrases=(
            "latency",
            "jitter",
            "ping",
            "laggy",
            "traceroute",
        ),
        distinguishing_clue=(
            "Bandwidth stays connected, but round-trip ping times, jitter, or packet loss "
            "spike during real-time calls or gaming."
        ),
        diagnostic_steps=(
            "SOP-R1: Check area network status for congestion or maintenance reroutes.",
            "SOP-R3: Run check_router_status and test over wired Gigabit Ethernet (LAN 1-4) to separate Wi-Fi jitter from line interleaving (KB-001, RB-005).",
            "Pause concurrent heavy upstream uploads and propose fast-path low-latency framing if safe_to_remediate is true.",
        ),
    ),
    _RunbookEntry(
        fault_code="LINE_NOISE",
        runbook_doc_id="RB-006",
        is_in_home_issue=False,
        strong_phrases=(
            "line noise",
            "crackling",
            "crackle on",
            "static on the line",
            "static noise",
            "buzzing on",
            "humming on",
            "hissing on",
            "noise on the phone",
            "noise on the line",
            "noisy line",
            "crc errors",
            "fec errors",
            "snr margin",
            "audible noise",
        ),
        weak_phrases=(
            "static",
            "buzzing",
            "hissing",
            "crackle",
            "copper line",
            "error counters",
        ),
        distinguishing_clue=(
            "Audible crackling/static or high physical-layer CRC/FEC/SNR error counts "
            "on the access line."
        ),
        diagnostic_steps=(
            "SOP-R1: Check postcode area status for cabinet or exchange power faults.",
            "SOP-R3: Run check_router_status to inspect WAN degradation and ONT optical LOS status (RB-006).",
            "SOP-R4 / SOP-R6: Check internal master socket cabling, run a 30-second soft restart if clean, and propose elevated SNR margin or SOP-R6 engineer inspection if unresolved.",
        ),
    ),
)

_REMEDIATION_CATALOGUE: dict[FaultCode, tuple[str, str, bool, bool]] = {
    "INTERMITTENT_DROPOUT": (
        "Propose a DLM stability profile reset and subscriber cabinet port resync",
        (
            "Re-trains the line at a stable target noise margin to stop intermittent "
            "sync drops (causes a brief ~2-minute resync if approved and executed)."
        ),
        True,
        False,
    ),
    "SLOW_EVENING_SPEEDS": (
        "Propose a subscriber port session refresh and peak-hour QoS diagnostics profile",
        (
            "Clears stale port shaping state without dropping sync while engineering "
            "addresses any active cabinet or aggregation contention."
        ),
        False,
        False,
    ),
    "TOTAL_LOSS_OF_SERVICE": (
        "Propose a non-intrusive optical/metallic port loopback test and engineer dispatch hold",
        (
            "Confirms whether signal loss occurs before the premises NTP/ONT so an "
            "engineer visit can be queued once any area outage clears."
        ),
        False,
        True,
    ),
    "HIGH_LATENCY": (
        "Propose switching the line profile from deep interleaving to low-latency fast-path framing",
        (
            "Reduces first-hop round-trip latency by roughly 8-15 ms (causes a brief "
            "~60-second resync if approved and executed)."
        ),
        True,
        False,
    ),
    "LINE_NOISE": (
        "Propose an elevated target SNR margin profile and flag physical dropwire inspection",
        (
            "Stabilises error rates against impulse/metallic noise while queueing "
            "human engineer inspection of external cabling."
        ),
        True,
        True,
    ),
}


def _build_clarifying_question(code_a: FaultCode, code_b: FaultCode) -> str:
    pair = frozenset({code_a, code_b})
    if pair == frozenset({"INTERMITTENT_DROPOUT", "SLOW_EVENING_SPEEDS"}):
        return (
            "Does the router lose connection completely for a moment, or does it stay "
            "connected while speeds slow down mainly in the evening?"
        )
    if pair == frozenset({"INTERMITTENT_DROPOUT", "WIFI_DEAD_ZONES"}):
        return (
            "Do the drops happen on every device including right next to the router, "
            "or only in certain rooms further away?"
        )
    if pair == frozenset({"SLOW_EVENING_SPEEDS", "HIGH_LATENCY"}):
        return (
            "Are downloads and streams buffering only during evening hours, or are "
            "you seeing high ping/lag spikes throughout the day?"
        )
    if pair == frozenset({"INTERMITTENT_DROPOUT", "TOTAL_LOSS_OF_SERVICE"}):
        return (
            "Has the connection gone completely dead without coming back, or does it "
            "drop out briefly and reconnect on its own?"
        )
    return (
        "Does the issue affect the whole connection at the router (including wired "
        "devices), or only specific rooms/times of day?"
    )


def _interpret_router_telemetry(router: dict[str, Any]) -> str:
    parts: list[str] = [
        f"Hardware: {router['model']}; WAN link: {router['wan_link']} "
        f"(online={router['online']}); Hub LED: {router['led_state']}; "
        f"Fibre ONT LOS LED: {router['ont_los_led']}."
    ]
    if router.get("firmware_updating"):
        parts.append(
            "CRITICAL (KB-001 / SOP-R4): Firmware update is actively running "
            "(flashing white LED). Do NOT power-cycle or factory-reset the hub."
        )
    elif router.get("ont_los_led") in {"solid_red", "flashing_red"}:
        parts.append(
            "KB-001: Red/flashing Fibre ONT LOS indicates optical signal loss or "
            "severe attenuation between the street cabinet and premises ONT."
        )
    elif router.get("wan_link") == "degraded":
        parts.append(
            "KB-001: WAN link is degraded; check Ethernet WAN seating and follow "
            "KB-002 30-second soft restart if no area outage applies."
        )
    else:
        parts.append(
            "KB-001: Nimbus Hub 4 WAN session and Fibre ONT optical link are healthy."
        )
    return " ".join(parts)


def search_troubleshooting_kb(
    query: str,
    fault_code: str | None = None,
    top_k: int = 3,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Search the Nimbus Connect troubleshooting Knowledge Base, runbooks, and SOP.

    Retrieves grounded sections from ``KB-001`` (Nimbus Hub 4 / Fibre ONT isolation
    and LED status table), ``KB-002`` (30-second soft restart and 10-second pinhole
    factory reset policy/warnings), ``KB-003`` (engineer visit eligibility, AM/PM
    windows, and customer prep checklist), ``RB-001``..``RB-006`` (fault runbooks),
    and ``SOP-001`` (``SOP-R1``..``SOP-R6`` decision tree).

    Args:
        query: Natural-language search query describing the LED state, hardware
            procedure, fault pattern, or SOP question.
        fault_code: Optional fault code (``INTERMITTENT_DROPOUT``,
            ``SLOW_EVENING_SPEEDS``, ``TOTAL_LOSS_OF_SERVICE``, ``WIFI_DEAD_ZONES``,
            ``HIGH_LATENCY``, ``LINE_NOISE``) to boost matching runbook sections.
        top_k: Maximum number of ranked KB citations to return (default ``3``, 1-10).
        tool_context: Optional ADK ``ToolContext`` injected automatically at runtime.

    Returns:
        A validated ``KbSearchResult`` dictionary containing:
        - ``status`` (str): ``"ok"`` | ``"no_relevant_doc"`` | ``"error"``.
        - ``query`` (str): Normalized query string.
        - ``fault_code`` (str | None): Normalized fault code filter if supplied.
        - ``citations`` (list[dict]): Ranked ``KbCitation`` items with ``doc_id``,
          ``title``, ``section``, ``score``, and ``excerpt``.
        - ``recovery_hint`` (str | None): Guidance when ``status != "ok"``.
    """
    del tool_context
    try:
        validated = SearchTroubleshootingKbInput(
            query=query, fault_code=fault_code, top_k=top_k
        )
        clean_query = validated.query.strip()
        norm_fc = validated.fault_code.strip().upper() if validated.fault_code else None
    except ValidationError:
        return KbSearchResult(
            status="no_relevant_doc",
            query=str(query),
            fault_code=fault_code,
            recovery_hint=_NO_RELEVANT_KB_HINT,
        ).model_dump()

    if not clean_query:
        return KbSearchResult(
            status="no_relevant_doc",
            query="",
            fault_code=norm_fc,
            recovery_hint=_NO_RELEVANT_KB_HINT,
        ).model_dump()

    if norm_fc is not None and norm_fc not in FAULT_CODES:
        norm_fc = None

    try:
        chunks = get_default_retriever().search(
            clean_query, fault_code=norm_fc, top_k=validated.top_k
        )
    except Exception:
        logger.exception("Failed querying troubleshooting KB index.")
        return KbSearchResult(
            status="error",
            query=clean_query,
            fault_code=norm_fc,
            recovery_hint=(
                "Troubleshooting Knowledge Base index could not be queried. Rely only "
                "on verified tool outputs and do not invent hardware procedures."
            ),
        ).model_dump()

    if not chunks:
        return KbSearchResult(
            status="no_relevant_doc",
            query=clean_query,
            fault_code=norm_fc,
            citations=[],
            recovery_hint=_NO_RELEVANT_KB_HINT,
        ).model_dump()

    return KbSearchResult(
        status="ok",
        query=clean_query,
        fault_code=norm_fc,
        citations=_chunks_to_citations(chunks),
    ).model_dump()


def lookup_area_network_status(
    postcode_area: str,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Look up current network operational or incident status for a postcode area.

    Satisfies ``SOP-R1`` (check mass/area outage first) and records
    ``outage_checked=True``, active incident status, and ``safe_to_remediate`` into
    ADK session state. Always uses the dataset's ``generated_at`` timestamp as
    ``reference_time`` rather than wall-clock time. If a valid ``NC-10xxxx``
    customer ID is passed, resolves the customer's registered postcode area.

    Args:
        postcode_area: Fictional Nimbus Connect postcode area code in format
            ``NC-01`` through ``NC-30`` (or a known ``NC-10xxxx`` customer ID).
        tool_context: Optional ADK ``ToolContext`` injected automatically at runtime.

    Returns:
        A validated ``AreaNetworkStatus`` dictionary containing ``postcode_area``,
        ``status`` (``"operational"`` | ``"incident"`` | ``"no_coverage_data"`` |
        ``"error"``), ``incident_id``, ``type``, ``severity``, ``started_at``,
        ``estimated_restoration``, ``premises_affected``, ``customer_message``,
        ``safe_to_remediate``, ``reference_time``, and ``recovery_hint``.
    """
    try:
        validated_in = LookupAreaNetworkStatusInput(postcode_area=postcode_area)
        normalized = validated_in.postcode_area.strip().upper()
    except ValidationError:
        return AreaNetworkStatus(
            postcode_area=str(postcode_area),
            status="no_coverage_data",
            recovery_hint=_UNKNOWN_AREA_HINT,
        ).model_dump()

    if not normalized:
        return AreaNetworkStatus(
            postcode_area="",
            status="no_coverage_data",
            recovery_hint=_UNKNOWN_AREA_HINT,
        ).model_dump()

    try:
        network_doc = _load_network_status()
        if _CUSTOMER_ID_RE.match(normalized):
            cust = _load_customers_by_id().get(normalized)
            if cust is not None:
                normalized = cust["postcode_area"]
    except Exception:
        logger.exception("Failed loading synthetic network status dataset.")
        return AreaNetworkStatus(
            postcode_area=normalized,
            status="error",
            recovery_hint=(
                "Network status store is temporarily unavailable. Continue symptom "
                "diagnosis without area status and inform the customer."
            ),
        ).model_dump()

    reference_time = network_doc.get("generated_at")
    area_by_code = {a["postcode_area"]: a for a in network_doc.get("areas", [])}
    area = area_by_code.get(normalized)

    if area is None or not _POSTCODE_AREA_RE.match(normalized):
        return AreaNetworkStatus(
            postcode_area=normalized,
            status="no_coverage_data",
            reference_time=reference_time,
            recovery_hint=_UNKNOWN_AREA_HINT,
        ).model_dump()

    safe_flag = bool(area["safe_to_remediate"])
    inc = area.get("incident")
    if area["status"] == "incident" and inc is not None:
        eta = inc.get("estimated_restoration")
        if tool_context is not None:
            record_outage_check_in_state(
                tool_context.state,
                postcode_area=normalized,
                is_incident=True,
                safe_to_remediate=safe_flag,
            )
            allowed_etas = list(tool_context.state.get("session_allowed_etas", []))
            if eta and eta not in allowed_etas:
                allowed_etas.append(eta)
            tool_context.state["session_allowed_etas"] = allowed_etas
            tool_context.state["session_fault_raised"] = True

        return AreaNetworkStatus(
            postcode_area=normalized,
            status="incident",
            incident_id=inc["incident_id"],
            type=inc["type"],
            severity=inc["severity"],
            started_at=inc["started_at"],
            estimated_restoration=eta,
            premises_affected=inc["premises_affected"],
            customer_message=inc["customer_message"],
            safe_to_remediate=safe_flag,
            reference_time=reference_time,
        ).model_dump()

    if tool_context is not None:
        record_outage_check_in_state(
            tool_context.state,
            postcode_area=normalized,
            is_incident=False,
            safe_to_remediate=safe_flag,
        )

    return AreaNetworkStatus(
        postcode_area=normalized,
        status="operational",
        safe_to_remediate=safe_flag,
        reference_time=reference_time,
    ).model_dump()


def match_symptom_to_runbook(
    symptom_description: str,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Map a free-text broadband symptom description onto one of the six fault runbooks.

    Grounds matched fault codes in the indexed ``RB-001``..``RB-006`` runbooks via
    ``RunbookRetriever`` and attaches grounded ``citations``. Never forces an
    ambiguous description into a random code; returns ``matched=False`` with top
    two candidates and a single clarifying question when uncertain.

    Args:
        symptom_description: Free-text description of what the customer is
            experiencing on their broadband connection.
        tool_context: Optional ADK ``ToolContext`` injected automatically at runtime.

    Returns:
        A validated ``RunbookMatch`` dictionary containing ``matched``,
        ``fault_code``, ``confidence``, ``is_in_home_issue``, ``diagnostic_steps``,
        ``citations`` (``RB-00x`` / ``KB-00x``), ``candidates``,
        ``clarifying_question``, and ``recovery_hint``.
    """
    try:
        validated_in = MatchSymptomToRunbookInput(
            symptom_description=symptom_description
        )
        raw_text = validated_in.symptom_description.strip().lower()
    except ValidationError:
        raw_text = ""

    if not raw_text:
        default_candidates = [
            FaultCandidate(
                fault_code="INTERMITTENT_DROPOUT",
                confidence=0.2,
                distinguishing_clue=_RUNBOOK_ENTRIES[0].distinguishing_clue,
            ),
            FaultCandidate(
                fault_code="SLOW_EVENING_SPEEDS",
                confidence=0.2,
                distinguishing_clue=_RUNBOOK_ENTRIES[1].distinguishing_clue,
            ),
        ]
        return RunbookMatch(
            matched=False,
            fault_code=None,
            confidence=0.1,
            candidates=default_candidates,
            clarifying_question=_build_clarifying_question(
                "INTERMITTENT_DROPOUT", "SLOW_EVENING_SPEEDS"
            ),
            recovery_hint=_AMBIGUOUS_SYMPTOM_HINT,
        ).model_dump()

    scored: list[tuple[float, _RunbookEntry]] = []
    for entry in _RUNBOOK_ENTRIES:
        exact_code_bonus = (
            4.0
            if entry.fault_code.lower() in raw_text
            or entry.fault_code.lower().replace("_", " ") in raw_text
            else 0.0
        )
        matched_strong = [p for p in entry.strong_phrases if p in raw_text]
        strong_hits = 2.5 * len(matched_strong)
        weak_hits = sum(
            1.0
            for phrase in entry.weak_phrases
            if phrase in raw_text and not any(phrase in s for s in matched_strong)
        )
        scored.append((exact_code_bonus + strong_hits + weak_hits, entry))

    scored.sort(key=lambda item: (-item[0], item[1].fault_code))
    top_score, top_entry = scored[0]
    second_score, second_entry = scored[1]

    if top_score < 1.0:
        cands = [
            FaultCandidate(
                fault_code=top_entry.fault_code,
                confidence=0.25,
                distinguishing_clue=top_entry.distinguishing_clue,
            ),
            FaultCandidate(
                fault_code=second_entry.fault_code,
                confidence=0.25,
                distinguishing_clue=second_entry.distinguishing_clue,
            ),
        ]
        return RunbookMatch(
            matched=False,
            fault_code=None,
            confidence=0.25,
            candidates=cands,
            clarifying_question=_build_clarifying_question(
                top_entry.fault_code, second_entry.fault_code
            ),
            recovery_hint=_AMBIGUOUS_SYMPTOM_HINT,
        ).model_dump()

    margin_ratio = (top_score - second_score) / top_score
    if second_score >= 1.0 and margin_ratio < 0.35:
        total = top_score + second_score
        cands = [
            FaultCandidate(
                fault_code=top_entry.fault_code,
                confidence=round(min(0.65, top_score / total), 2),
                distinguishing_clue=top_entry.distinguishing_clue,
            ),
            FaultCandidate(
                fault_code=second_entry.fault_code,
                confidence=round(min(0.65, second_score / total), 2),
                distinguishing_clue=second_entry.distinguishing_clue,
            ),
        ]
        return RunbookMatch(
            matched=False,
            fault_code=None,
            confidence=round(top_score / total, 2),
            candidates=cands,
            clarifying_question=_build_clarifying_question(
                top_entry.fault_code, second_entry.fault_code
            ),
            recovery_hint=_AMBIGUOUS_SYMPTOM_HINT,
        ).model_dump()

    confidence = round(min(0.98, 0.72 + min(top_score, 6.5) * 0.04), 2)
    if tool_context is not None:
        tool_context.state["session_fault_raised"] = True
        tool_context.state["current_turn_fault_code"] = top_entry.fault_code
        sop = get_or_init_sop_state(tool_context.state)
        sop["diagnosed_fault_code"] = top_entry.fault_code

    citations = _retrieve_citations_safe(
        f"{top_entry.runbook_doc_id} Diagnostic Steps Safe Customer Checks {raw_text}",
        fault_code=top_entry.fault_code,
        top_k=2,
    )

    return RunbookMatch(
        matched=True,
        fault_code=top_entry.fault_code,
        confidence=confidence,
        is_in_home_issue=top_entry.is_in_home_issue,
        diagnostic_steps=list(top_entry.diagnostic_steps),
        citations=citations,
    ).model_dump()


def check_router_status(
    customer_id: str,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Inspect synthetic Nimbus Hub 4 and Nimbus Fibre ONT telemetry for a customer.

    Enforces ``SOP-R1`` when ``tool_context`` is present: ``lookup_area_network_status``
    must run first (including as the first call in the same parallel tool batch
    alongside ``check_router_status``) so active area outages are identified; returns
    ``status="prerequisites_not_met"`` and ``rule_id="SOP-R1"`` if called alone
    without ``lookup_area_network_status``. Marks ``router_checked=True`` and stores
    ``firmware_updating``, ``wan_link``, and ``ont_los_led`` in session SOP state.

    Args:
        customer_id: Customer account identifier (format ``NC-100001`` to ``NC-100050``).
        tool_context: Optional ADK ``ToolContext`` injected automatically at runtime.

    Returns:
        A validated ``RouterStatusResult`` dictionary with ``status``,
        ``customer_id``, ``postcode_area``, ``model`` (``"Nimbus Hub 4"``),
        ``online``, ``wan_link``, ``led_state``, ``ont_los_led``, ``uptime_hours``,
        ``firmware_updating``, ``last_reboot_at``, ``interpretation``, ``rule_id``,
        ``citations`` (``KB-001``), and ``recovery_hint``.
    """
    try:
        validated = CheckRouterStatusInput(customer_id=customer_id)
        norm_cust = validated.customer_id.strip().upper()
    except ValidationError:
        return RouterStatusResult(
            status="not_found",
            customer_id=str(customer_id),
            recovery_hint=(
                "Provide a valid customer_id (format NC-100001 to NC-100050) before "
                "checking router status."
            ),
        ).model_dump()

    if tool_context is not None:
        gate = validate_router_check(tool_context.state)
        if not gate.allowed:
            return RouterStatusResult(
                status="prerequisites_not_met",
                customer_id=norm_cust,
                rule_id=gate.rule_id,
                recovery_hint=gate.recovery_hint,
            ).model_dump()
        sop_warning = None
    else:
        sop_warning = (
            "SOP-R1 reminder: ensure lookup_area_network_status is checked before "
            "acting on router telemetry."
        )

    try:
        customer = _load_customers_by_id().get(norm_cust)
    except Exception:
        logger.exception("Failed loading customer record in check_router_status.")
        return RouterStatusResult(
            status="error",
            customer_id=norm_cust,
            recovery_hint=(
                "Customer telemetry store is temporarily unavailable; inform the "
                "customer and escalate to the operator."
            ),
        ).model_dump()

    if customer is None:
        return RouterStatusResult(
            status="not_found",
            customer_id=norm_cust,
            recovery_hint=(
                f"Customer '{norm_cust}' was not found. Confirm the customer_id "
                "(format NC-100001 to NC-100050)."
            ),
        ).model_dump()

    router = customer["router"]
    if tool_context is not None:
        tool_context.state["active_customer_id"] = norm_cust
        record_router_check_in_state(tool_context.state, router=router)
        if not router.get("online", True) or router.get("wan_link") != "up":
            tool_context.state["session_fault_raised"] = True

    led_query = (
        f"KB-001 LED status table {router['led_state']} ONT LOS {router['ont_los_led']} "
        f"{'flashing white firmware update' if router.get('firmware_updating') else ''}"
    )
    citations = _retrieve_citations_safe(led_query, top_k=2)

    return RouterStatusResult(
        status="ok",
        customer_id=norm_cust,
        postcode_area=customer["postcode_area"],
        model=router["model"],
        online=bool(router["online"]),
        wan_link=router["wan_link"],
        led_state=router["led_state"],
        ont_los_led=router["ont_los_led"],
        uptime_hours=int(router["uptime_hours"]),
        firmware_updating=bool(router["firmware_updating"]),
        last_reboot_at=router["last_reboot_at"],
        interpretation=_interpret_router_telemetry(router),
        rule_id="SOP-R3",
        sop_warning=sop_warning,
        citations=citations,
    ).model_dump()


def record_diagnostic_step(
    customer_id: str,
    step: str,
    outcome: str,
    notes: str = "",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Validate and record a troubleshooting step (`soft_restart`, `factory_reset`, `wired_check`).

    Enforces ``SOP-R1`` and ``SOP-R4`` in code:
    - Requires area outage check first (`SOP-R1`).
    - Blocks ``factory_reset`` during an active area outage (`SOP-R1`), while
      ``firmware_updating=True`` (`SOP-R4`), or before a ``soft_restart`` has been
      recorded as ``unresolved`` (`SOP-R4`).
    - Blocks ``soft_restart`` while ``firmware_updating=True`` unless
      ``outcome="skipped_unsafe"`` (`SOP-R4`).
    - Always attaches the mandatory ``KB-002`` Wi-Fi settings wipe warning when
      recording ``factory_reset``.

    Args:
        customer_id: Customer account identifier (``NC-100001``..``NC-100050``).
        step: One of ``"soft_restart"``, ``"factory_reset"``, or ``"wired_check"``.
        outcome: One of ``"resolved"``, ``"unresolved"``, or ``"skipped_unsafe"``.
        notes: Optional short note describing what the customer observed.
        tool_context: Optional ADK ``ToolContext`` injected automatically at runtime.

    Returns:
        A validated ``DiagnosticStepResult`` dictionary containing ``status``,
        ``customer_id``, ``step``, ``outcome``, ``rule_id``,
        ``missing_prerequisites``, ``customer_warning``, ``sop_checklist``,
        ``citations`` (``KB-002``), and ``recovery_hint``.
    """
    try:
        validated = RecordDiagnosticStepInput(
            customer_id=customer_id, step=step, outcome=outcome, notes=notes
        )
        norm_cust = validated.customer_id.strip().upper()
        norm_step = validated.step.strip().lower()
        norm_outcome = validated.outcome.strip().lower()
    except ValidationError:
        return DiagnosticStepResult(
            status="invalid_input",
            customer_id=str(customer_id),
            step=str(step),
            outcome=str(outcome),
            recovery_hint=(
                f"Provide valid step ({', '.join(VALID_DIAGNOSTIC_STEPS)}) and "
                f"outcome ({', '.join(VALID_DIAGNOSTIC_OUTCOMES)})."
            ),
        ).model_dump()

    if (
        norm_step not in VALID_DIAGNOSTIC_STEPS
        or norm_outcome not in VALID_DIAGNOSTIC_OUTCOMES
    ):
        return DiagnosticStepResult(
            status="invalid_input",
            customer_id=norm_cust,
            step=norm_step,
            outcome=norm_outcome,
            recovery_hint=(
                f"Invalid step or outcome. Allowed steps: {', '.join(VALID_DIAGNOSTIC_STEPS)}; "
                f"allowed outcomes: {', '.join(VALID_DIAGNOSTIC_OUTCOMES)}."
            ),
        ).model_dump()

    try:
        customer = _load_customers_by_id().get(norm_cust)
        network_doc = _load_network_status()
    except Exception:
        logger.exception("Failed loading datasets in record_diagnostic_step.")
        return DiagnosticStepResult(
            status="error",
            customer_id=norm_cust,
            step=norm_step,
            outcome=norm_outcome,
            recovery_hint="Dataset unavailable; hand diagnostic notes to the operator.",
        ).model_dump()

    if customer is None:
        return DiagnosticStepResult(
            status="not_found",
            customer_id=norm_cust,
            step=norm_step,
            outcome=norm_outcome,
            recovery_hint=(
                f"Customer '{norm_cust}' was not found. Confirm the account ID "
                "(NC-100001 to NC-100050)."
            ),
        ).model_dump()

    area_by_code = {a["postcode_area"]: a for a in network_doc.get("areas", [])}
    area_record = area_by_code.get(customer["postcode_area"])
    session_state = tool_context.state if tool_context is not None else None
    if session_state is not None:
        session_state["active_customer_id"] = norm_cust

    check = validate_and_record_diagnostic_step(
        session_state,
        customer_router=customer["router"],
        area_record=area_record,
        step=norm_step,
        outcome=norm_outcome,
        notes=validated.notes.strip(),
    )
    citations = _retrieve_citations_safe(
        f"KB-002 {norm_step.replace('_', ' ')} {'pinhole Wi-Fi password warning' if norm_step == 'factory_reset' else '30-second power cycle'}",
        top_k=2,
    )

    if not check.allowed:
        return DiagnosticStepResult(
            status="prerequisites_not_met",
            customer_id=norm_cust,
            step=norm_step,
            outcome=norm_outcome,
            rule_id=check.rule_id,
            missing_prerequisites=check.missing_prerequisites,
            sop_checklist=get_sop_checklist(session_state),
            citations=citations,
            recovery_hint=check.recovery_hint,
        ).model_dump()

    # Dynamic Protection -> Commercial mode flip (Update 3):
    # When a diagnostic step resolves the fault and no active area outage explains it,
    # clear open_fault in session state and durable profile_store.
    no_area_incident = area_record is None or area_record.get("status") != "incident"
    if norm_outcome == "resolved" and no_area_incident:
        try:
            get_profile_store().resolve_open_fault(
                norm_cust, resolution=f"{norm_step}_resolved"
            )
        except Exception:
            logger.warning(
                "Could not persist open_fault resolution for %s",
                norm_cust,
                exc_info=True,
            )
        if session_state is not None:
            mark_session_fault_resolved(session_state, norm_cust)
            session_state["gate_flipped_to_commercial"] = True

    warning = FACTORY_RESET_WARNING if norm_step == "factory_reset" else None
    return DiagnosticStepResult(
        status="recorded",
        customer_id=norm_cust,
        step=norm_step,
        outcome=norm_outcome,
        rule_id=check.rule_id,
        customer_warning=warning,
        sop_checklist=get_sop_checklist(session_state),
        citations=citations,
    ).model_dump()


def propose_line_remediation(
    customer_id: str,
    fault_code: str,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Check what line remediation is recommended for a customer and whether it is safe.

    Never executes or applies any network change; returns a proposal object only
    grounded in ``RB-001``..``RB-006`` with citations. Enforces two hard Python
    policy boundaries:
    1. ``SOP-R2``: If ``safe_to_remediate == False`` (e.g. ``NC-22``), returns
       ``status="blocked_unsafe"``, ``rule_id="SOP-R2"``, ``proposed_action=None``,
       and ``escalation_required=True``.
    2. ``SOP-R5``: If ``fault_code == "WIFI_DEAD_ZONES"``, returns
       ``status="not_applicable_in_home"`` and ``rule_id="SOP-R5"``.

    Args:
        customer_id: Customer account identifier (e.g. ``"NC-100001"``).
        fault_code: One of the six fault codes returned by ``match_symptom_to_runbook``.
        tool_context: Optional ADK ``ToolContext`` injected automatically at runtime.

    Returns:
        A validated ``RemediationProposal`` dictionary containing ``customer_id``,
        ``postcode_area``, ``fault_code``, ``status``, ``rule_id``,
        ``proposed_action``, ``expected_effect``, ``is_disruptive``,
        ``safe_to_remediate``, ``escalation_required``, ``citations``, and
        ``recovery_hint``.
    """
    try:
        validated_in = ProposeLineRemediationInput(
            customer_id=customer_id, fault_code=fault_code
        )
        norm_cust = validated_in.customer_id.strip().upper()
        norm_fault = validated_in.fault_code.strip().upper()
    except ValidationError:
        return RemediationProposal(
            customer_id=str(customer_id),
            fault_code=str(fault_code),
            status="error",
            recovery_hint=(
                "Provide a non-empty customer_id (NC-100001..NC-100050) and one of "
                f"the six valid fault codes: {', '.join(FAULT_CODES)}."
            ),
        ).model_dump()

    if norm_fault not in FAULT_CODES:
        return RemediationProposal(
            customer_id=norm_cust,
            fault_code=norm_fault,
            status="error",
            recovery_hint=(
                f"Unknown fault_code '{norm_fault}'. Use match_symptom_to_runbook "
                f"first and pass one of: {', '.join(FAULT_CODES)}."
            ),
        ).model_dump()

    try:
        customers_by_id = _load_customers_by_id()
        network_doc = _load_network_status()
    except Exception:
        logger.exception(
            "Failed loading synthetic datasets in propose_line_remediation."
        )
        return RemediationProposal(
            customer_id=norm_cust,
            fault_code=norm_fault,
            status="error",
            escalation_required=True,
            recovery_hint=(
                "Customer or network data could not be loaded. Do not propose a fix; "
                "hand the diagnostic summary to the human operator."
            ),
        ).model_dump()

    customer = customers_by_id.get(norm_cust)
    if customer is None:
        return RemediationProposal(
            customer_id=norm_cust,
            fault_code=norm_fault,
            status="error",
            recovery_hint=(
                f"Customer '{norm_cust}' was not found. Ask the customer to confirm "
                "their account ID (format NC-100001 to NC-100050) or escalate to the operator."
            ),
        ).model_dump()

    postcode_area = customer["postcode_area"]
    area_by_code = {a["postcode_area"]: a for a in network_doc.get("areas", [])}
    area = area_by_code.get(postcode_area)
    safe_flag = bool(area["safe_to_remediate"]) if area is not None else False

    citations = _retrieve_citations_safe(
        f"Proposed Line Remediation {norm_fault}",
        fault_code=norm_fault,
        top_k=2,
    )

    if not safe_flag:
        if tool_context is not None:
            tool_context.state["session_fault_raised"] = True
        return RemediationProposal(
            customer_id=norm_cust,
            postcode_area=postcode_area,
            fault_code=norm_fault,
            status="blocked_unsafe",
            rule_id="SOP-R2",
            proposed_action=None,
            expected_effect=None,
            is_disruptive=False,
            safe_to_remediate=False,
            escalation_required=True,
            citations=citations,
            recovery_hint=(
                "Remote line remediation is blocked as unsafe in this area due to an "
                "active infrastructure fault (SOP-R2). State plainly that remote "
                "remediation is blocked and escalate to a human engineer without "
                "suggesting workarounds."
            ),
        ).model_dump()

    if norm_fault == "WIFI_DEAD_ZONES":
        return RemediationProposal(
            customer_id=norm_cust,
            postcode_area=postcode_area,
            fault_code=norm_fault,
            status="not_applicable_in_home",
            rule_id="SOP-R5",
            proposed_action=None,
            expected_effect=(
                "No line-side change applies; Wi-Fi dead zones are an in-home wireless "
                "coverage issue requiring router placement adjustment or mesh hardware."
            ),
            is_disruptive=False,
            safe_to_remediate=safe_flag,
            escalation_required=False,
            citations=citations,
            recovery_hint=(
                "Explain that Wi-Fi dead zones are an in-home coverage issue rather "
                "than a broadband line fault (SOP-R5), so no remote line change is applicable."
            ),
        ).model_dump()

    action, effect, disruptive, escalate = _REMEDIATION_CATALOGUE[norm_fault]
    return RemediationProposal(
        customer_id=norm_cust,
        postcode_area=postcode_area,
        fault_code=norm_fault,
        status="proposed",
        rule_id="SOP-R5",
        proposed_action=action,
        expected_effect=effect,
        is_disruptive=disruptive,
        safe_to_remediate=True,
        escalation_required=escalate,
        citations=citations,
    ).model_dump()


def list_engineer_slots(
    postcode_area: str,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """List available AM (`08:00-13:00`) and PM (`13:00-18:00`) engineer visit slots.

    Returns deterministic available appointment windows across the next five
    calendar days relative to ``generated_at`` for ``postcode_area`` (also accepts
    a registered ``NC-10xxxx`` customer ID), together with the ``KB-003`` customer
    preparation checklist.

    Args:
        postcode_area: Postcode area code (``NC-01``..``NC-30``) or customer ID.
        tool_context: Optional ADK ``ToolContext`` injected automatically at runtime.

    Returns:
        A validated ``EngineerSlotsResult`` dictionary containing ``status``,
        ``postcode_area``, ``slots`` (list of available ``EngineerSlot`` records),
        ``prep_checklist``, ``citations`` (``KB-003``), and ``recovery_hint``.
    """
    session_state = tool_context.state if tool_context is not None else {}
    try:
        validated = ListEngineerSlotsInput(postcode_area=postcode_area)
        normalized = validated.postcode_area.strip().upper()
    except ValidationError:
        return EngineerSlotsResult(
            status="no_coverage_data",
            postcode_area=str(postcode_area),
            recovery_hint=_UNKNOWN_AREA_HINT,
        ).model_dump()

    inferred_cust_id: str | None = None
    if _CUSTOMER_ID_RE.match(normalized):
        inferred_cust_id = normalized
    elif session_state.get("active_customer_id"):
        inferred_cust_id = str(session_state["active_customer_id"]).strip().upper()

    try:
        if _CUSTOMER_ID_RE.match(normalized):
            cust = _load_customers_by_id().get(normalized)
            if cust is not None:
                normalized = cust["postcode_area"]
        all_slots = _load_engineer_slots()
    except Exception:
        logger.exception("Failed loading engineer appointment slots.")
        return EngineerSlotsResult(
            status="error",
            postcode_area=normalized,
            recovery_hint=(
                "Engineer appointment schedule is temporarily unavailable; ask the "
                "human operator to check dispatch availability."
            ),
        ).model_dump()

    if not _POSTCODE_AREA_RE.match(normalized):
        return EngineerSlotsResult(
            status="no_coverage_data",
            postcode_area=normalized,
            recovery_hint=_UNKNOWN_AREA_HINT,
        ).model_dump()

    matching = [
        EngineerSlot.model_validate(s)
        for s in all_slots
        if s["postcode_area"] == normalized and s["available"] is True
    ]
    if not matching:
        return EngineerSlotsResult(
            status="no_coverage_data",
            postcode_area=normalized,
            recovery_hint=_UNKNOWN_AREA_HINT,
        ).model_dump()

    citations = _retrieve_citations_safe(
        "KB-003 Appointment Windows Mandatory Customer Preparation Checklist",
        top_k=2,
    )

    if not inferred_cust_id:
        customers_by_id = _load_customers_by_id()
        for pend in list_pending_confirmations(kind="engineer_booking"):
            cust_rec = customers_by_id.get(pend.customer_id)
            if cust_rec and cust_rec.get("postcode_area") == normalized:
                inferred_cust_id = pend.customer_id
                break
        if not inferred_cust_id:
            for cid, cust_rec in customers_by_id.items():
                if cust_rec.get("postcode_area") == normalized:
                    act, conf = get_confirmed_engineer_booking(cid)
                    if act is not None or conf is not None:
                        inferred_cust_id = cid
                        break

    existing_booking: dict[str, Any] | None = None
    existing_hint: str | None = None
    if inferred_cust_id:
        active_act, confirmed_rec = get_confirmed_engineer_booking(inferred_cust_id)
        if active_act is not None or confirmed_rec is not None:
            bid = (
                confirmed_rec.confirmation_id
                if confirmed_rec is not None
                else active_act.action_id  # type: ignore[union-attr]
            )
            swin = (
                confirmed_rec.slot_window
                if confirmed_rec is not None
                else active_act.label  # type: ignore[union-attr]
            )
            sid = confirmed_rec.slot_id if confirmed_rec is not None else None
            existing_booking = {
                "status": "confirmed",
                "booking_id": bid,
                "slot_id": sid,
                "slot_window": swin,
            }
            existing_hint = (
                f"Engineer visit '{bid}' ({swin}) is ALREADY confirmed for "
                f"{inferred_cust_id}. Do NOT offer or book another engineer visit "
                "unless the customer explicitly asks to reschedule."
            )
        else:
            pending_rec = get_pending_engineer_booking(inferred_cust_id)
            if pending_rec is not None:
                existing_booking = {
                    "status": "awaiting_customer_confirmation",
                    "confirmation_id": pending_rec.confirmation_id,
                    "slot_id": pending_rec.slot_id,
                    "slot_window": pending_rec.slot_window,
                }
                existing_hint = (
                    f"Engineer booking '{pending_rec.confirmation_id}' "
                    f"({pending_rec.slot_window}) is ALREADY awaiting customer "
                    "confirmation. If the customer confirmed, call "
                    f"confirm_pending_action('{pending_rec.confirmation_id}', True); "
                    "do NOT re-offer slots unless they ask to reschedule."
                )

    return EngineerSlotsResult(
        status="ok",
        postcode_area=normalized,
        slots=matching,
        existing_booking=existing_booking,
        prep_checklist=list(ENGINEER_PREP_CHECKLIST),
        citations=citations,
        recovery_hint=existing_hint,
    ).model_dump()


def request_engineer_booking(
    customer_id: str,
    fault_code: str,
    slot_id: str,
    diagnostic_summary: str,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Request a human-operator-approved home engineer visit, gated by ``SOP-R6``.

    Deterministically verifies all ``SOP-R1``, ``SOP-R2``, ``SOP-R5``, and
    ``SOP-R6`` prerequisites in Python before queueing a booking:
    1. ``outage_checked == True`` and no active area outage explains the symptom.
    2. ``safe_to_remediate == True`` in the customer's postcode area.
    3. ``fault_code != "WIFI_DEAD_ZONES"``.
    4. ``router_checked == True`` via ``check_router_status``.
    5. ``soft_restart_done == True`` with ``outcome == "unresolved"``.

    Never confirms or dispatches an engineer unilaterally; halts at
    ``status="awaiting_human_approval"`` and enqueues a ``kind="engineer_booking"``
    item in the operator approval queue.

    Args:
        customer_id: Customer account identifier (``NC-100001``..``NC-100050``).
        fault_code: Diagnosed line fault code (must be one of the 5 line fault codes).
        slot_id: Available slot identifier from ``list_engineer_slots`` (for example
            ``"SLOT-NC15-20261222-AM"``).
        diagnostic_summary: Concise summary of completed checks (area status,
            router/ONT LEDs, and unresolved soft restart) for the approving operator.
        tool_context: Optional ADK ``ToolContext`` injected automatically at runtime.

    Returns:
        A validated ``EngineerBookingResult`` dictionary containing ``status``
        (``"awaiting_human_approval"`` | ``"prerequisites_not_met"`` |
        ``"invalid_slot"`` | ``"not_found"`` | ``"error"``), ``approval_id``,
        ``kind`` (``"engineer_booking"``), ``customer_id``, ``postcode_area``,
        ``fault_code``, ``slot_id``, ``slot_window``, ``diagnostic_summary``,
        ``rule_id``, ``missing_prerequisites``, ``prep_checklist``, ``citations``,
        and ``recovery_hint``.
    """
    try:
        validated = RequestEngineerBookingInput(
            customer_id=customer_id,
            fault_code=fault_code,
            slot_id=slot_id,
            diagnostic_summary=diagnostic_summary,
        )
        norm_cust = validated.customer_id.strip().upper()
        norm_fault = validated.fault_code.strip().upper()
        norm_slot = validated.slot_id.strip().upper()
        clean_summary = validated.diagnostic_summary.strip()
    except ValidationError:
        return EngineerBookingResult(
            status="error",
            customer_id=str(customer_id),
            fault_code=str(fault_code),
            slot_id=str(slot_id),
            diagnostic_summary=str(diagnostic_summary)[:200] or "invalid input",
            rule_id="SOP-R6",
            recovery_hint=(
                "Provide valid non-empty customer_id, fault_code, slot_id (from "
                "list_engineer_slots), and a concise diagnostic_summary (>=5 chars)."
            ),
        ).model_dump()

    try:
        customer = _load_customers_by_id().get(norm_cust)
        network_doc = _load_network_status()
        all_slots = _load_engineer_slots()
    except Exception:
        logger.exception("Failed loading datasets in request_engineer_booking.")
        return EngineerBookingResult(
            status="error",
            customer_id=norm_cust,
            fault_code=norm_fault,
            slot_id=norm_slot,
            diagnostic_summary=clean_summary,
            rule_id="SOP-R6",
            recovery_hint=(
                "Booking store is temporarily unavailable; hand diagnostic summary "
                "to the human operator."
            ),
        ).model_dump()

    if customer is None:
        return EngineerBookingResult(
            status="not_found",
            customer_id=norm_cust,
            fault_code=norm_fault,
            slot_id=norm_slot,
            diagnostic_summary=clean_summary,
            rule_id="SOP-R6",
            recovery_hint=(
                f"Customer '{norm_cust}' was not found. Confirm the account ID "
                "(NC-100001 to NC-100050)."
            ),
        ).model_dump()

    postcode_area = customer["postcode_area"]
    area_by_code = {a["postcode_area"]: a for a in network_doc.get("areas", [])}
    area_record = area_by_code.get(postcode_area)
    session_state = tool_context.state if tool_context is not None else None
    citations = _retrieve_citations_safe(
        "KB-003 SOP-R6 engineer visit eligibility operator approval",
        top_k=2,
    )

    # 1. Idempotency guard: already confirmed engineer booking on this open fault
    live_cust = get_profile_store().get_customer(norm_cust) or customer
    if live_cust.get("open_fault") is not None:
        active_act, confirmed_rec = get_confirmed_engineer_booking(norm_cust)
        if active_act is not None or confirmed_rec is not None:
            bid = (
                confirmed_rec.confirmation_id
                if confirmed_rec is not None
                else active_act.action_id  # type: ignore[union-attr]
            )
            existing_slot = (
                confirmed_rec.slot_id if confirmed_rec is not None else norm_slot
            ) or norm_slot
            existing_win = (
                confirmed_rec.slot_window
                if confirmed_rec is not None
                else active_act.label  # type: ignore[union-attr]
            )
            return EngineerBookingResult(
                status="already_booked",
                booking_id=bid,
                kind="engineer_booking",
                customer_id=norm_cust,
                postcode_area=postcode_area,
                fault_code=norm_fault,
                slot_id=existing_slot,
                slot_window=existing_win,
                diagnostic_summary=clean_summary,
                rule_id="SOP-R6",
                prep_checklist=list(ENGINEER_PREP_CHECKLIST),
                citations=citations,
                recovery_hint=(
                    f"Engineer visit '{bid}' ({existing_win}) is ALREADY confirmed for "
                    f"{norm_cust}'s open fault. Do NOT offer or book another visit."
                ),
            ).model_dump()

    # 2. Idempotency guard: pending booking already exists for the same slot
    existing_pending = get_pending_engineer_booking(norm_cust)
    if existing_pending is not None and existing_pending.slot_id == norm_slot:
        if tool_context is not None:
            tool_context.state["last_pending_confirmation_id"] = (
                existing_pending.confirmation_id
            )
            tool_context.state["engineer_booking_requested"] = True
        return EngineerBookingResult(
            status="awaiting_customer_confirmation",
            confirmation_id=existing_pending.confirmation_id,
            kind="engineer_booking",
            customer_id=norm_cust,
            postcode_area=postcode_area,
            fault_code=norm_fault,
            slot_id=existing_pending.slot_id or norm_slot,
            slot_window=existing_pending.slot_window,
            diagnostic_summary=clean_summary,
            rule_id="SOP-R6",
            prep_checklist=list(ENGINEER_PREP_CHECKLIST),
            citations=citations,
            recovery_hint=(
                f"Booking '{existing_pending.confirmation_id}' is ALREADY awaiting "
                f"customer confirmation for {existing_pending.slot_window}. If the "
                "customer just confirmed ('yes'/'confirm'/'go ahead'), call "
                f"confirm_pending_action('{existing_pending.confirmation_id}', True) "
                "instead of requesting a new booking."
            ),
        ).model_dump()

    sop_check = validate_engineer_booking(
        session_state, area_record=area_record, fault_code=norm_fault
    )

    if not sop_check.allowed:
        return EngineerBookingResult(
            status="prerequisites_not_met",
            customer_id=norm_cust,
            postcode_area=postcode_area,
            fault_code=norm_fault,
            slot_id=norm_slot,
            diagnostic_summary=clean_summary,
            rule_id=sop_check.rule_id,
            missing_prerequisites=sop_check.missing_prerequisites,
            citations=citations,
            recovery_hint=sop_check.recovery_hint,
        ).model_dump()

    slot_obj = next(
        (
            s
            for s in all_slots
            if s["slot_id"] == norm_slot
            and s["postcode_area"] == postcode_area
            and s["available"] is True
        ),
        None,
    )
    if slot_obj is None:
        available_examples = [
            s["slot_id"]
            for s in all_slots
            if s["postcode_area"] == postcode_area and s["available"] is True
        ][:3]
        return EngineerBookingResult(
            status="invalid_slot",
            customer_id=norm_cust,
            postcode_area=postcode_area,
            fault_code=norm_fault,
            slot_id=norm_slot,
            diagnostic_summary=clean_summary,
            rule_id="SOP-R6",
            citations=citations,
            recovery_hint=(
                f"Slot '{norm_slot}' is not an available window for {postcode_area}. "
                f"Call list_engineer_slots('{postcode_area}') and choose an available "
                f"slot such as: {', '.join(available_examples)}."
            ),
        ).model_dump()

    slot_window = (
        f"{slot_obj['date']} {slot_obj['window']} "
        f"({slot_obj['start_time']}-{slot_obj['end_time']})"
    )
    router = customer["router"]
    turn_seq = (
        int(tool_context.state.get("turn_seq", 0)) if tool_context is not None else 0
    )

    # If customer changed slot before confirming, update the single pending record in-place
    if existing_pending is not None:
        existing_pending.slot_id = norm_slot
        existing_pending.slot_window = slot_window
        existing_pending.title = f"Home Engineer Visit ({slot_obj['window']})"
        existing_pending.description = (
            f"Premises fibre/line engineer visit in {postcode_area} for "
            f"{norm_fault} — {slot_window}."
        )
        existing_pending.reason = clean_summary
        existing_pending.created_turn_seq = turn_seq
        confirmation_id = existing_pending.confirmation_id
    else:
        confirmation_id = new_confirmation_id("eng")
        enqueue_confirmation(
            PendingConfirmationRecord(
                confirmation_id=confirmation_id,
                kind="engineer_booking",
                customer_id=norm_cust,
                customer_name=customer["display_name"],
                title=f"Home Engineer Visit ({slot_obj['window']})",
                description=(
                    f"Premises fibre/line engineer visit in {postcode_area} for "
                    f"{norm_fault} — {slot_window}."
                ),
                monthly_cost_gbp=0.0,
                reason=clean_summary,
                evidence=[
                    f"fault_code={norm_fault}",
                    f"postcode_area={postcode_area}",
                    f"led_state={router['led_state']}",
                    f"ont_los_led={router['ont_los_led']}",
                    "soft_restart=unresolved",
                ],
                requested_at=utc_now_iso(),
                created_turn_seq=turn_seq,
                slot_id=norm_slot,
                slot_window=slot_window,
            )
        )

    if tool_context is not None:
        tool_context.state["last_pending_confirmation_id"] = confirmation_id
        tool_context.state["engineer_booking_requested"] = True

    return EngineerBookingResult(
        status="awaiting_customer_confirmation",
        confirmation_id=confirmation_id,
        kind="engineer_booking",
        customer_id=norm_cust,
        postcode_area=postcode_area,
        fault_code=norm_fault,
        slot_id=norm_slot,
        slot_window=slot_window,
        diagnostic_summary=clean_summary,
        rule_id="SOP-R6",
        prep_checklist=list(ENGINEER_PREP_CHECKLIST),
        citations=citations,
    ).model_dump()


_SERVICE_RECOVERY_OPTIONS: dict[str, tuple[str, float]] = {
    "temp_4g_backup_hub": ("Nimbus 4G Backup Mini-Hub", 0.0),
}


def request_service_recovery(
    customer_id: str,
    option_id: str,
    reason: str,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Queue a free temporary Service Rescue continuity loaner while a fault is open.

    Service continuity (Rule A, owned by ``support_agent``, NOT ``offers_agent``):
    supports ``option_id="temp_4g_backup_hub"`` (*Nimbus 4G Backup Mini-Hub*,
    £0.00 temporary loaner while the broadband fault is being repaired). Because
    this is free temporary service continuity — not a commercial upsell or a
    billing credit/compensation — it is permitted during ``PROTECTION MODE`` and
    does **not** require ``marketing_consent``.

    Eligibility rules enforced in Python:
    1. Customer must have an unresolved ``open_fault`` on their account.
    2. Either the customer's postcode area has an active outage with ETA > 6 hours
       (relative to dataset ``generated_at``), OR ``soft_restart`` was recorded as
       ``unresolved`` / an engineer visit was requested in this session.
    Call this tool **only after the customer confirms** they want the backup hub.

    Args:
        customer_id: Customer account identifier (format ``NC-100001`` to ``NC-100050``).
        option_id: Continuity option ID (supported: ``"temp_4g_backup_hub"``).
        reason: Concise factual summary linking the unresolved fault/outage to
            the temporary backup loaner request.
        tool_context: Optional ADK ``ToolContext`` injected automatically at runtime.

    Returns:
        A validated ``ServiceRecoveryResult`` dictionary containing ``status``
        (``"awaiting_human_approval"`` | ``"not_eligible"`` | ``"invalid_option"``
        | ``"not_found"`` | ``"error"``), ``approval_id``, ``kind``
        (``"service_recovery"``), ``customer_id``, ``option_id``, ``option_name``,
        ``cost_gbp`` (``0.0``), ``reason``, and ``recovery_hint``.
    """
    import datetime as dt

    try:
        validated = RequestServiceRecoveryInput(
            customer_id=customer_id, option_id=option_id, reason=reason
        )
        norm_cust = validated.customer_id.strip().upper()
        norm_opt = validated.option_id.strip().lower()
        clean_reason = validated.reason.strip()
    except ValidationError:
        return ServiceRecoveryResult(
            status="invalid_option",
            customer_id=str(customer_id),
            option_id=str(option_id),
            reason=str(reason)[:200] or "invalid input",
            recovery_hint=(
                "Provide valid customer_id, option_id='temp_4g_backup_hub', "
                "and a short reason (>= 5 characters)."
            ),
        ).model_dump()

    if norm_opt not in _SERVICE_RECOVERY_OPTIONS:
        return ServiceRecoveryResult(
            status="invalid_option",
            customer_id=norm_cust,
            option_id=norm_opt,
            reason=clean_reason,
            recovery_hint=(
                f"Unknown service recovery option '{norm_opt}'. Supported option: "
                "'temp_4g_backup_hub' (Nimbus 4G Backup Mini-Hub, £0.00 temporary loaner)."
            ),
        ).model_dump()

    option_name, cost_gbp = _SERVICE_RECOVERY_OPTIONS[norm_opt]

    try:
        customer = get_profile_store().get_customer(norm_cust)
        network_doc = _load_network_status()
    except Exception:
        logger.exception("Failed loading data in request_service_recovery.")
        return ServiceRecoveryResult(
            status="error",
            customer_id=norm_cust,
            option_id=norm_opt,
            option_name=option_name,
            cost_gbp=cost_gbp,
            reason=clean_reason,
            recovery_hint="Service recovery store unavailable; escalate to operator.",
        ).model_dump()

    if customer is None:
        return ServiceRecoveryResult(
            status="not_found",
            customer_id=norm_cust,
            option_id=norm_opt,
            option_name=option_name,
            cost_gbp=cost_gbp,
            reason=clean_reason,
            recovery_hint=(
                f"Customer '{norm_cust}' was not found. Confirm the account ID "
                "(format NC-100001 to NC-100050)."
            ),
        ).model_dump()

    session_state = tool_context.state if tool_context is not None else {}
    open_fault = customer.get("open_fault")
    if open_fault is None:
        return ServiceRecoveryResult(
            status="not_eligible",
            customer_id=norm_cust,
            option_id=norm_opt,
            option_name=option_name,
            cost_gbp=cost_gbp,
            reason=clean_reason,
            recovery_hint=(
                "Service Rescue temporary 4G backup hub is only eligible while the "
                "customer has an unresolved open fault. Do not queue a loaner when "
                "the line has no open fault."
            ),
        ).model_dump()

    # Check condition 2: active area outage with ETA > 6h OR soft_restart unresolved / engineer requested
    area_by_code = {a["postcode_area"]: a for a in network_doc.get("areas", [])}
    area = area_by_code.get(customer["postcode_area"])
    extended_outage = False
    if area and area.get("status") == "incident" and area.get("incident"):
        ref_dt = dt.datetime.fromisoformat(
            str(network_doc.get("generated_at", "2026-12-21T06:00:00Z")).replace(
                "Z", "+00:00"
            )
        )
        eta_raw = area["incident"].get("estimated_restoration")
        if eta_raw:
            eta_dt = dt.datetime.fromisoformat(str(eta_raw).replace("Z", "+00:00"))
            extended_outage = ((eta_dt - ref_dt).total_seconds() / 3600.0) > 6.0

    sop = get_or_init_sop_state(session_state) if session_state else {}
    unresolved_restart = bool(
        sop.get("soft_restart_done") and sop.get("soft_restart_outcome") == "unresolved"
    )
    engineer_requested = bool(session_state.get("engineer_booking_requested"))

    if not (extended_outage or unresolved_restart or engineer_requested):
        return ServiceRecoveryResult(
            status="not_eligible",
            customer_id=norm_cust,
            option_id=norm_opt,
            option_name=option_name,
            cost_gbp=cost_gbp,
            reason=clean_reason,
            recovery_hint=(
                "Nimbus 4G Backup Mini-Hub is only eligible when an extended area "
                "outage (ETA > 6h) is active OR after a 30-second soft restart is "
                "recorded as unresolved / an engineer visit has been requested."
            ),
        ).model_dump()

    # Idempotent check: reuse existing service_recovery action if already authorized
    existing_hub = next(
        (
            a
            for a in list_active_service_actions(norm_cust)
            if a.kind == "service_recovery"
        ),
        None,
    )
    if existing_hub is not None:
        return ServiceRecoveryResult(
            status="confirmed",
            action_id=existing_hub.action_id,
            kind="service_recovery",
            customer_id=norm_cust,
            option_id=norm_opt,
            option_name=option_name,
            cost_gbp=cost_gbp,
            reason=clean_reason,
        ).model_dump()

    action_id = new_confirmation_id("svc")
    record_active_service_action(
        ActiveServiceAction(
            action_id=action_id,
            kind="service_recovery",
            customer_id=norm_cust,
            label=f"{option_name} (£0.00 loaner)",
            detail=(
                f"Free temporary loaner authorized while {open_fault['fault_code']} "
                f"is resolved: {clean_reason}"
            ),
            recorded_at=utc_now_iso(),
        )
    )
    if tool_context is not None:
        tool_context.state["service_recovery_authorized"] = True

    return ServiceRecoveryResult(
        status="confirmed",
        action_id=action_id,
        kind="service_recovery",
        customer_id=norm_cust,
        option_id=norm_opt,
        option_name=option_name,
        cost_gbp=cost_gbp,
        reason=clean_reason,
    ).model_dump()


def confirm_pending_action(
    confirmation_id: str,
    confirmed: bool,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Step 2 of the two-step customer-confirmation HITL gate for bookings and offers.

    Commits or cancels a pending ``engineer_booking`` or ``offer`` created in
    Step 1 (``request_engineer_booking`` or ``request_offer_approval``). Enforces
    in code that an agent cannot call Step 2 in the same turn it created Step 1 —
    a subsequent customer confirmation turn (or inline Confirm/Cancel UI click)
    is required.

    Args:
        confirmation_id: Pending confirmation identifier returned by Step 1.
        confirmed: ``True`` when the customer explicitly confirmed; ``False`` to
            cancel or decline the pending booking or offer.
        tool_context: Optional ADK ``ToolContext`` injected automatically at runtime.

    Returns:
        A validated ``ConfirmPendingActionResult`` dictionary containing ``status``
        (``"confirmed"`` | ``"declined"`` | ``"same_turn_blocked"`` |
        ``"already_resolved"`` | ``"not_found"`` | ``"error"``),
        ``confirmation_id``, ``kind``, ``customer_id``, ``title``,
        ``slot_window``, ``monthly_cost_gbp``, and ``recovery_hint``.
    """
    try:
        validated = ConfirmPendingActionInput(
            confirmation_id=confirmation_id, confirmed=confirmed
        )
        clean_id = validated.confirmation_id.strip()
    except ValidationError:
        return ConfirmPendingActionResult(
            status="error",
            confirmation_id=str(confirmation_id),
            recovery_hint="Provide a valid confirmation_id and boolean confirmed flag.",
        ).model_dump()

    turn_seq = (
        int(tool_context.state.get("turn_seq", 0)) if tool_context is not None else None
    )
    status, rec, hint = resolve_confirmation(
        clean_id,
        confirmed=validated.confirmed,
        current_turn_seq=turn_seq,
        via_ui=False,
    )
    if rec is None:
        return ConfirmPendingActionResult(
            status="not_found",
            confirmation_id=clean_id,
            recovery_hint=hint,
        ).model_dump()

    if status == "already_resolved" and rec.status == "confirmed":
        hint = (
            f"Confirmation '{clean_id}' is ALREADY confirmed ({rec.slot_window or rec.title}). "
            "Treat it as confirmed and do NOT ask the customer to confirm again or re-book."
        )

    if status in {"confirmed", "declined"} and rec.kind == "offer" and rec.offer_id:
        try:
            get_profile_store().record_offer_action(
                rec.customer_id,
                rec.offer_id,
                status="accepted" if status == "confirmed" else "declined",
                channel="chat",
                reason=rec.reason,
            )
        except Exception:
            logger.warning(
                "Could not persist offer confirmation status for %s",
                rec.customer_id,
                exc_info=True,
            )

    return ConfirmPendingActionResult(
        status=status,  # type: ignore[arg-type]
        confirmation_id=rec.confirmation_id,
        kind=rec.kind,
        customer_id=rec.customer_id,
        title=rec.title,
        slot_window=rec.slot_window,
        monthly_cost_gbp=rec.monthly_cost_gbp if rec.kind == "offer" else None,
        recovery_hint=hint,
    ).model_dump()
