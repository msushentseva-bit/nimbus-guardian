"""Guardian — 4-Panel Enterprise Demo & Context Inspector (FastAPI + ADK Runner).

Serves a single-page four-panel enterprise view:
1. Conversation (Column 1, full height — SSE streaming chat + inline confirmations)
2. Unified Customer Data (Column 2, full height — CDP view: Customer Data,
   Product Data, Service History, Sentiment Trend, and all 10 Context slots)
3. Network Data (Column 3 top — live OSS/Network view always showing real area
   outage & premises ONT/router telemetry on load, plus non-blocking
   `Queried · HH:MM` flash badges and compact SOP/KB strip as tools execute)
4. Customer Value Management (Column 3 bottom — Protection/Commercial mode bar,
   Next Best Offers, and live Offer History feedback loop with 90d cooldown)

Run locally (keep bound to 127.0.0.1 for local demoing):
    ENABLE_DEMO_DEBUG_ROUTES=true uv run uvicorn app.ui.server:app --host 127.0.0.1 --port 8080
"""

from __future__ import annotations

import asyncio
import datetime as dt
import functools
import json
import logging
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from google.adk.runners import Runner
from google.genai import types
from pydantic import BaseModel, Field

from app.agent import app as adk_app
from app.app_utils.services import build_database_session_service
from app.config import DATA_DIR
from app.memory.extractor import schedule_background_extraction
from app.memory.profile_store import (
    DECLINE_COOLDOWN_DAYS,
    get_profile_store,
)
from app.memory.working_context import (
    is_session_fault_resolved,
    mark_session_fault_resolved,
    merge_context_facts,
    read_working_facts,
)
from app.observability.logging_config import (
    bind_ui_session_id,
    register_session_tool_queue,
    reset_ui_session_id,
    unregister_session_tool_queue,
)
from app.plugins.greeting_guard import is_pure_greeting
from app.plugins.redaction import scrub_text
from app.plugins.sentiment import (
    SentimentLabel,
    TrendDirection,
    append_sentiment_turn,
    compute_sentiment_trend,
)
from app.plugins.service_state_gate import (
    detect_frustration,
    evaluate_service_state_gate,
)
from app.plugins.troubleshooting_sop import (
    ActiveServiceAction,
    PendingConfirmationRecord,
    clear_pending_confirmations,
    get_sop_checklist,
    list_active_service_actions,
    list_pending_confirmations,
    resolve_confirmation,
)
from app.tools.offer_tools import compute_matched_offers_view, load_offer_catalogue

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"
NETWORK_STATUS_PATH = DATA_DIR / "network_status.json"

app = FastAPI(title="Nimbus Connect — Guardian")

CONTEXT_SLOT_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Household & Work",
        ("works_from_home", "runs_business", "multiple_users", "has_children"),
    ),
    (
        "Usage",
        ("heavy_evening_use", "gaming_household", "streaming_heavy", "smart_home"),
    ),
    (
        "Property & Coverage",
        ("property_size", "dead_zones"),
    ),
)


@functools.lru_cache(maxsize=2)
def _load_network_by_area() -> dict[str, dict[str, Any]]:
    doc = json.loads(NETWORK_STATUS_PATH.read_text(encoding="utf-8"))
    return {a["postcode_area"]: a for a in doc.get("areas", [])}


def _debug_routes_enabled() -> bool:
    return os.getenv("ENABLE_DEMO_DEBUG_ROUTES", "false").strip().lower() == "true"


def _parse_iso_utc(raw: str) -> dt.datetime:
    cleaned = raw.strip()
    if len(cleaned) == 10:
        return dt.datetime.fromisoformat(f"{cleaned}T00:00:00+00:00")
    return dt.datetime.fromisoformat(cleaned.replace("Z", "+00:00"))


def _days_until(contract_end_date: str, reference_iso: str) -> int:
    ref_date = _parse_iso_utc(reference_iso).date()
    end_date = dt.date.fromisoformat(contract_end_date)
    return (end_date - ref_date).days


class ChatRequest(BaseModel):
    """A customer message arriving from the chat pane."""

    session_id: str = Field(..., min_length=1, max_length=128)
    customer_id: str = Field(..., min_length=1, max_length=32)
    message: str = Field(..., min_length=1, max_length=2000)


class ContextFact(BaseModel):
    """One durable or session-scoped fact about connection usage."""

    key: str
    value: Any
    source_quote: str
    captured_at: str
    confidence: float
    is_new_this_session: bool = False


class ContextSlotView(BaseModel):
    """One of the 10 closed-vocabulary slots in CDP Customer Context."""

    group: str
    key: str
    populated: bool
    value: Any = None
    source_quote: str = ""
    is_new_this_session: bool = False


class ActiveAddonView(BaseModel):
    """Active commercial add-on on the customer's account."""

    offer_id: str
    name: str
    monthly_cost_gbp: float


class FaultHistoryItemView(BaseModel):
    """Past resolved service ticket on the customer's account."""

    fault_code: str
    raised_at: str
    resolved_at: str
    resolution: str


class SentimentTurnView(BaseModel):
    """Per-turn deterministic 5-point sentiment entry."""

    turn: int
    score: int = 0
    label: SentimentLabel
    snippet: str = ""


class ActiveServiceActionView(BaseModel):
    """Compact status chip for a confirmed service action (engineer or 4G hub)."""

    action_id: str
    kind: Literal["engineer_booking", "service_recovery"]
    label: str
    detail: str
    recorded_at: str


class PendingConfirmationView(BaseModel):
    """Pending two-step customer confirmation record."""

    confirmation_id: str
    kind: Literal["offer", "engineer_booking"]
    customer_id: str
    customer_name: str
    title: str
    description: str
    monthly_cost_gbp: float
    slot_id: str | None = None
    slot_window: str | None = None
    offer_id: str | None = None
    reason: str
    evidence: list[str]
    requested_at: str
    status: Literal["pending", "confirmed", "declined"] = "pending"


class MatchedOfferView(BaseModel):
    """Read-only Next Best Offer card rendered in the CVM panel."""

    rank: int = 1
    offer_id: str
    name: str
    description: str
    monthly_cost_gbp: float
    matched_facts: list[str]
    customer_quote: str | None = None
    is_new_match: bool
    gate_status: Literal[
        "held", "eligible", "awaiting_confirmation", "confirmed", "declined"
    ]
    status_label: str
    confirmation_id: str | None = None


class OfferHistoryItemView(BaseModel):
    """One past or newly recorded entry in CVM Offer History (Feedback Loop)."""

    offer_id: str
    offer_name: str
    monthly_cost_gbp: float
    offered_at: str
    channel: Literal["chat", "email", "app"]
    status: Literal["accepted", "declined"]
    in_cooldown: bool = False
    reason: str


class UnifiedCustomerDataView(BaseModel):
    """Column 2: Unified Customer Data (CDP view — strictly customer-level)."""

    display_name: str
    customer_id: str
    address: str
    postcode_area: str
    customer_since: str
    marketing_consent: bool
    contact_phone: str
    contact_email: str

    plan_name: str
    monthly_fee_gbp: float
    tier_label: str
    contract_end_date: str
    days_until_contract_end: int
    equipment: list[str]
    active_addons: list[ActiveAddonView]

    current_ticket_status: Literal["Open", "Resolved", "None"]
    current_ticket_code: str | None = None
    current_ticket_raised_at: str | None = None
    active_service_actions: list[ActiveServiceActionView]
    fault_history: list[FaultHistoryItemView]

    current_sentiment: SentimentLabel | None = None
    current_sentiment_score: int | None = None
    sentiment_trend: TrendDirection = "awaiting"
    sentiment_trend_label: str = "Awaiting"
    sentiment_history: list[SentimentTurnView]

    populated_count: int
    total_slots: int = 10
    context_slots: list[ContextSlotView]


class AreaOssView(BaseModel):
    """Live OSS area / mass-outage status for the customer's postcode area."""

    postcode_area: str
    status: Literal["incident", "operational"]
    status_label: str
    incident_id: str | None = None
    incident_type: str | None = None
    severity: str | None = None
    started_at: str | None = None
    estimated_restoration: str | None = None
    premises_affected: int | None = None
    customer_message: str | None = None
    safe_to_remediate: bool
    last_updated: str
    queried_state: Literal["idle", "querying", "queried"] = "idle"
    queried_at: str | None = None


class RouterOssView(BaseModel):
    """Live OSS line, ONT, and router telemetry for the customer's premises."""

    model: str
    ont_model: str = "Nimbus Fibre ONT"
    online: bool
    wan_link: Literal["up", "down", "degraded"]
    led_state: str
    ont_los_led: str
    uptime_hours: int
    firmware_updating: bool
    last_reboot_at: str
    queried_state: Literal["idle", "querying", "queried"] = "idle"
    queried_at: str | None = None


class KbSopStripView(BaseModel):
    """Compact SOP rule & retrieved KB citation strip at the bottom of Network Data."""

    queried_state: Literal["idle", "querying", "queried"] = "idle"
    queried_at: str | None = None
    sop_rules: dict[str, str]
    citations: list[dict[str, str]]


class NetworkDataView(BaseModel):
    """Column 3 Top: Live OSS Network Data (always visible immediately on load)."""

    address: str
    postcode_area: str
    area: AreaOssView
    router: RouterOssView
    kb_sop: KbSopStripView


class CvmView(BaseModel):
    """Column 3 Bottom: Customer Value Management (Next Best Offers + History)."""

    mode: Literal["COMMERCIAL MODE", "PROTECTION MODE"]
    gate_open: bool
    gate_reason: str | None = None
    marketing_consent: bool
    accepted_count: int
    declined_count: int
    next_best_offers: list[MatchedOfferView]
    offer_history: list[OfferHistoryItemView]


class CustomerContextView(BaseModel):
    """Complete payload powering all 4 enterprise panels (plus backward-compatible fields)."""

    customer_id: str
    display_name: str
    plan_name: str
    postcode_area: str
    marketing_consent: bool
    open_fault_code: str | None
    offers_gate: Literal["open", "blocked"]
    offers_gate_mode: Literal["COMMERCIAL MODE", "PROTECTION MODE"]
    offers_gate_reason: str | None
    sop_checklist: dict[str, bool]
    active_service_actions: list[ActiveServiceActionView]
    pending_confirmations: list[PendingConfirmationView]
    facts: list[ContextFact]
    matched_offers: list[MatchedOfferView]
    debug_routes_enabled: bool = False
    cdp: UnifiedCustomerDataView
    network_data: NetworkDataView
    cvm: CvmView


class ConfirmationDecision(BaseModel):
    """Customer's explicit Confirm / Decline decision on a pending action."""

    confirmed: bool


def _action_to_view(action: ActiveServiceAction) -> ActiveServiceActionView:
    return ActiveServiceActionView(
        action_id=action.action_id,
        kind=action.kind,
        label=action.label,
        detail=action.detail,
        recorded_at=action.recorded_at,
    )


def _confirmation_to_view(rec: PendingConfirmationRecord) -> PendingConfirmationView:
    return PendingConfirmationView(
        confirmation_id=rec.confirmation_id,
        kind=rec.kind,
        customer_id=rec.customer_id,
        customer_name=rec.customer_name,
        title=rec.title,
        description=rec.description,
        monthly_cost_gbp=rec.monthly_cost_gbp,
        slot_id=rec.slot_id,
        slot_window=rec.slot_window,
        offer_id=rec.offer_id,
        reason=rec.reason,
        evidence=list(rec.evidence),
        requested_at=rec.requested_at,
        status=rec.status,
    )


def _default_query_badges() -> dict[str, Any]:
    return {
        "area": {"queried_state": "idle", "queried_at": None},
        "router": {"queried_state": "idle", "queried_at": None},
        "kb_sop": {
            "queried_state": "idle",
            "queried_at": None,
            "sop_rules": {
                "SOP-R1": "pending",
                "SOP-R3": "pending",
                "SOP-R4": "pending",
                "SOP-R6": "pending",
            },
            "citations": [],
        },
    }


def _apply_tool_event_to_query_badges(
    qbadges: dict[str, Any],
    sop_state: dict[str, Any],
    ev: dict[str, Any],
) -> list[dict[str, Any]]:
    """Update non-blocking `Queried · HH:MM` badges & SOP/KB strip from live tool events."""
    phase = ev.get("phase")
    tname = str(ev.get("tool_name", ""))
    hhmm = str(ev.get("queried_at") or "")
    res = ev.get("result") if isinstance(ev.get("result"), dict) else {}
    emitted: list[dict[str, Any]] = []

    kb_box = qbadges.setdefault(
        "kb_sop",
        {
            "queried_state": "idle",
            "queried_at": None,
            "sop_rules": {
                "SOP-R1": "pending",
                "SOP-R3": "pending",
                "SOP-R4": "pending",
                "SOP-R6": "pending",
            },
            "citations": [],
        },
    )

    def _merge_citations(raw_cits: list[Any]) -> None:
        seen = {(c["doc_id"], c["section"]) for c in kb_box["citations"]}
        for c in raw_cits:
            if isinstance(c, dict) and c.get("doc_id"):
                pair = (str(c["doc_id"]), str(c.get("section", "")))
                if pair not in seen:
                    seen.add(pair)
                    kb_box["citations"].append({"doc_id": pair[0], "section": pair[1]})

    if tname == "lookup_area_network_status":
        if phase == "start":
            qbadges["area"] = {"queried_state": "querying", "queried_at": hhmm}
            emitted.append(
                {"kind": "network_query", "section": "area", **qbadges["area"]}
            )
        elif phase == "finish":
            qbadges["area"] = {"queried_state": "queried", "queried_at": hhmm}
            emitted.append(
                {"kind": "network_query", "section": "area", **qbadges["area"]}
            )
            kb_box["sop_rules"]["SOP-R1"] = "pass"
            kb_box["queried_state"] = "queried"
            kb_box["queried_at"] = hhmm
            emitted.append({"kind": "network_query", "section": "kb_sop", **kb_box})

    elif tname == "check_router_status":
        if phase == "start":
            qbadges["router"] = {"queried_state": "querying", "queried_at": hhmm}
            emitted.append(
                {"kind": "network_query", "section": "router", **qbadges["router"]}
            )
        elif phase == "finish":
            qbadges["router"] = {"queried_state": "queried", "queried_at": hhmm}
            emitted.append(
                {"kind": "network_query", "section": "router", **qbadges["router"]}
            )
            kb_box["sop_rules"]["SOP-R3"] = (
                "pass" if res.get("status") == "ok" else "blocked"
            )
            _merge_citations(res.get("citations") or [])
            kb_box["queried_state"] = "queried"
            kb_box["queried_at"] = hhmm
            emitted.append({"kind": "network_query", "section": "kb_sop", **kb_box})

    elif tname in {
        "search_troubleshooting_kb",
        "match_symptom_to_runbook",
        "record_diagnostic_step",
        "request_engineer_booking",
    }:
        if phase == "start":
            kb_box["queried_state"] = "querying"
            kb_box["queried_at"] = hhmm
            emitted.append({"kind": "network_query", "section": "kb_sop", **kb_box})
        elif phase == "finish":
            _merge_citations(res.get("citations") or [])
            if tname == "record_diagnostic_step":
                kb_box["sop_rules"]["SOP-R4"] = (
                    "pass" if res.get("status") == "recorded" else "blocked"
                )
            elif tname == "request_engineer_booking":
                kb_box["sop_rules"]["SOP-R6"] = (
                    "pass"
                    if res.get("status")
                    in {"awaiting_customer_confirmation", "already_booked"}
                    else "blocked"
                )
            elif sop_state.get("soft_restart_done"):
                kb_box["sop_rules"]["SOP-R4"] = "pass"
            kb_box["queried_state"] = "queried"
            kb_box["queried_at"] = hhmm
            emitted.append({"kind": "network_query", "section": "kb_sop", **kb_box})

    return emitted


class GuardianBridge:
    """The single seam between the 4-panel enterprise UI and the ADK runtime."""

    def __init__(self) -> None:
        self._session_service: Any = None
        self._runner: Runner | None = None
        self._session_states: dict[str, dict[str, Any]] = {}
        self._resolved_area_overrides: set[str] = set()

    def _get_runtime(self) -> tuple[Any, Runner]:
        if self._session_service is None or self._runner is None:
            try:
                root_llm = adk_app.root_agent.canonical_model
                shared_client = root_llm.api_client
                for tool in getattr(adk_app.root_agent, "tools", []):
                    sub = getattr(tool, "agent", None)
                    if sub is not None:
                        sub_llm = sub.canonical_model
                        if hasattr(sub_llm, "client") and sub_llm.client is None:
                            sub_llm.client = shared_client
            except Exception:
                logger.debug("Could not pre-share genai Client.", exc_info=True)

            self._session_service = build_database_session_service()
            self._runner = Runner(
                app=adk_app,
                session_service=self._session_service,
                auto_create_session=True,
            )
        return self._session_service, self._runner

    async def _load_session_state(
        self, customer_id: str, session_id: str | None
    ) -> dict[str, Any]:
        if not session_id:
            return {}
        if session_id in self._session_states:
            return self._session_states[session_id]
        if self._session_service is not None:
            try:
                sess = await self._session_service.get_session(
                    app_name=adk_app.name,
                    user_id=customer_id,
                    session_id=session_id,
                )
                if sess is not None and isinstance(sess.state, dict):
                    self._session_states[session_id] = dict(sess.state)
                    return self._session_states[session_id]
            except Exception:
                logger.warning("Could not read persisted session state.", exc_info=True)
        return {}

    def _build_network_data_view(
        self,
        customer: dict[str, Any],
        address_str: str,
        session_state: dict[str, Any],
    ) -> NetworkDataView:
        """Build live OSS Network Data (always populated immediately on page load)."""
        norm_cust = customer["customer_id"]
        area_code = customer["postcode_area"]
        area_record = dict(_load_network_by_area().get(area_code) or {})
        resolved_override = (
            norm_cust in self._resolved_area_overrides
            or is_session_fault_resolved(session_state, norm_cust)
        )

        qbadges = session_state.get("query_badges")
        if not isinstance(qbadges, dict):
            qbadges = _default_query_badges()

        area_q = qbadges.get("area") or {}
        router_q = qbadges.get("router") or {}
        kb_q = qbadges.get("kb_sop") or _default_query_badges()["kb_sop"]

        is_incident = area_record.get("status") == "incident" and not resolved_override
        inc = area_record.get("incident") or {}

        area_view = AreaOssView(
            postcode_area=area_code,
            status="incident" if is_incident else "operational",
            status_label=(
                "Active Mass Outage" if is_incident else "Operational — No mass outage"
            ),
            incident_id=inc.get("incident_id") if is_incident else None,
            incident_type=inc.get("type") if is_incident else None,
            severity=inc.get("severity") if is_incident else None,
            started_at=inc.get("started_at") if is_incident else None,
            estimated_restoration=(
                inc.get("estimated_restoration") if is_incident else None
            ),
            premises_affected=inc.get("premises_affected") if is_incident else None,
            customer_message=inc.get("customer_message") if is_incident else None,
            safe_to_remediate=(
                True
                if resolved_override
                else bool(area_record.get("safe_to_remediate", True))
            ),
            last_updated=str(
                area_record.get("last_updated")
                or customer.get("generated_at", "2026-12-21T06:00:00Z")
            ),
            queried_state=area_q.get("queried_state", "idle"),
            queried_at=area_q.get("queried_at"),
        )

        r = dict(customer.get("router") or {})
        if resolved_override:
            r.update(
                {
                    "online": True,
                    "wan_link": "up",
                    "led_state": "broadband_solid_green",
                    "ont_los_led": "off",
                    "firmware_updating": False,
                    "uptime_hours": max(1, int(r.get("uptime_hours") or 0)),
                }
            )

        router_view = RouterOssView(
            model=str(r.get("model", "Nimbus Hub 4")),
            ont_model="Nimbus Fibre ONT",
            online=bool(r.get("online", True)),
            wan_link=r.get("wan_link", "up"),
            led_state=str(r.get("led_state", "broadband_solid_green")),
            ont_los_led=str(r.get("ont_los_led", "off")),
            uptime_hours=int(r.get("uptime_hours", 0)),
            firmware_updating=bool(r.get("firmware_updating", False)),
            last_reboot_at=str(r.get("last_reboot_at", "")),
            queried_state=router_q.get("queried_state", "idle"),
            queried_at=router_q.get("queried_at"),
        )

        kb_view = KbSopStripView(
            queried_state=kb_q.get("queried_state", "idle"),
            queried_at=kb_q.get("queried_at"),
            sop_rules=dict(kb_q.get("sop_rules") or {}),
            citations=list(kb_q.get("citations") or []),
        )

        return NetworkDataView(
            address=address_str,
            postcode_area=area_code,
            area=area_view,
            router=router_view,
            kb_sop=kb_view,
        )

    async def stream_reply(
        self, session_id: str, customer_id: str, message: str
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield live SSE events: sentiment | status | network_query | token | fact | gate | confirmation | done."""
        norm_cust = customer_id.strip().upper()
        customer = get_profile_store().get_customer(norm_cust)
        if customer is None:
            yield {
                "kind": "error",
                "message": f"Unknown customer_id '{norm_cust}'.",
            }
            return

        session_service, runner = self._get_runtime()

        existing_session = await session_service.get_session(
            app_name=adk_app.name,
            user_id=norm_cust,
            session_id=session_id,
        )
        cached_state = dict(self._session_states.get(session_id) or {})
        if existing_session is not None and isinstance(existing_session.state, dict):
            for k, v in existing_session.state.items():
                cached_state.setdefault(k, v)

        frustrated, _ = detect_frustration(message)
        prior_was_frustrated = bool(cached_state.get("customer_frustrated"))
        prior_turn_seq = int(cached_state.get("turn_seq", 0))
        next_turn_seq = prior_turn_seq + 1

        sentiment_hist = append_sentiment_turn(
            cached_state, turn_seq=next_turn_seq, message=message
        )
        curr_sent = sentiment_hist[-1]
        curr_score = int(curr_sent.get("score", 0))
        trend_dir, trend_lbl = compute_sentiment_trend(sentiment_hist)
        is_active_frustrated = (curr_score == -2) or frustrated

        qbadges = cached_state.get("query_badges")
        if not isinstance(qbadges, dict):
            qbadges = _default_query_badges()
            cached_state["query_badges"] = qbadges

        emitted_conf_ids = list(cached_state.get("emitted_confirmation_ids") or [])

        turn_state_delta: dict[str, Any] = {
            "active_customer_id": norm_cust,
            "latest_user_message": scrub_text(message),
            "customer_frustrated": is_active_frustrated,
            "turn_seq": next_turn_seq,
            "sentiment_history": sentiment_hist,
            "query_badges": qbadges,
            "emitted_confirmation_ids": emitted_conf_ids,
        }
        cached_state.update(turn_state_delta)
        self._session_states[session_id] = cached_state

        if existing_session is None:
            await session_service.create_session(
                app_name=adk_app.name,
                user_id=norm_cust,
                session_id=session_id,
                state=turn_state_delta,
            )

        yield {
            "kind": "sentiment",
            "current": curr_sent["label"],
            "score": curr_score,
            "trend": trend_dir,
            "trend_label": trend_lbl,
            "history": sentiment_hist,
        }

        prior_facts = set(read_working_facts(cached_state, norm_cust).keys())
        existing_pending = list_pending_confirmations(customer_id=norm_cust)
        existing_actions = list_active_service_actions(norm_cust)
        already_emitted = set(emitted_conf_ids) | {
            c.confirmation_id for c in existing_pending
        }

        greeting_only = is_pure_greeting(message)
        first_name = (
            str(customer.get("display_name") or "").strip().split(" ", 1)[0] or "there"
        )
        # Strictly pass ONLY customer_id, first_name, and postcode_area — NEVER
        # pass network status, router telemetry, open_fault, address, or offers!
        # When pending confirmations or active service actions exist on the session,
        # pass their IDs so coordinator & specialists call confirm_pending_action
        # instead of re-offering or minting duplicate bookings across turns.
        active_state_parts: list[str] = []
        if not greeting_only:
            if existing_pending:
                pend_desc = ", ".join(
                    f"confirmation_id={c.confirmation_id} (kind={c.kind}"
                    + (f", slot={c.slot_window or c.slot_id}" if c.slot_id else "")
                    + (f", offer_id={c.offer_id}" if c.offer_id else "")
                    + ")"
                    for c in existing_pending
                )
                active_state_parts.append(f"pending_confirmations=[{pend_desc}]")
            if existing_actions:
                act_desc = ", ".join(
                    f"{a.action_id} ({a.kind}: {a.label})" for a in existing_actions
                )
                active_state_parts.append(f"confirmed_actions=[{act_desc}]")

        state_header = (
            f"[Active session state: {'; '.join(active_state_parts)}]\n"
            if active_state_parts
            else ""
        )
        tagged_prompt = (
            f"[Customer metadata: customer_id={norm_cust}, "
            f"first_name={first_name}, "
            f"postcode_area={customer['postcode_area']}]\n"
            f"{state_header}"
            f"{message}"
        )
        content = types.Content(
            role="user", parts=[types.Part.from_text(text=tagged_prompt)]
        )

        yield {
            "kind": "status",
            "text": "Replying..." if greeting_only else "Routing request...",
        }

        merged_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        tool_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        register_session_tool_queue(session_id, tool_q)

        # Bind ContextVar BEFORE spawning _run_agent() so inner AgentTool
        # sub-agent invocations (support_agent / offers_agent) inherit session_id!
        ctx_token = bind_ui_session_id(session_id)
        try:

            async def _forward_tool_events() -> None:
                while True:
                    tev = await tool_q.get()
                    if tev.get("_stop"):
                        break
                    for sse_item in _apply_tool_event_to_query_badges(
                        qbadges,
                        cached_state.get("sop_state") or {},
                        tev,
                    ):
                        await merged_q.put(sse_item)

            async def _run_agent() -> None:
                try:
                    async for event in runner.run_async(
                        user_id=norm_cust,
                        session_id=session_id,
                        new_message=content,
                        state_delta=turn_state_delta,
                    ):
                        if event.content and event.content.parts:
                            for part in event.content.parts:
                                fc = getattr(part, "function_call", None)
                                if fc is not None:
                                    fname = getattr(fc, "name", "")
                                    if fname == "support_agent":
                                        await merged_q.put(
                                            {
                                                "kind": "status",
                                                "text": "Support specialist querying network & kit...",
                                            }
                                        )
                                    elif fname == "offers_agent":
                                        await merged_q.put(
                                            {
                                                "kind": "status",
                                                "text": "Offers specialist checking eligibility...",
                                            }
                                        )
                                elif event.author == "nimbus_guardian" and getattr(
                                    part, "text", None
                                ):
                                    await merged_q.put(
                                        {"kind": "token", "text": part.text}
                                    )
                finally:
                    await tool_q.put({"_stop": True})

            forward_task = asyncio.create_task(_forward_tool_events())
            agent_task = asyncio.create_task(_run_agent())
        finally:
            reset_ui_session_id(ctx_token)

        async def _wait_both() -> None:
            try:
                await asyncio.gather(agent_task, forward_task)
            finally:
                unregister_session_tool_queue(session_id, tool_q)
                await merged_q.put({"_done": True})

        waiter = asyncio.create_task(_wait_both())
        while True:
            item = await merged_q.get()
            if item.get("_done"):
                break
            yield item
        await waiter

        updated_session = await session_service.get_session(
            app_name=adk_app.name,
            user_id=norm_cust,
            session_id=session_id,
        )
        updated_state: dict[str, Any] = (
            dict(updated_session.state)
            if updated_session is not None and isinstance(updated_session.state, dict)
            else {}
        )
        updated_state.update(turn_state_delta)
        updated_state["query_badges"] = qbadges
        updated_state["sentiment_history"] = sentiment_hist
        self._session_states[session_id] = updated_state

        new_working = read_working_facts(updated_state, norm_cust)
        for key, fact in new_working.items():
            if key not in prior_facts:
                yield {
                    "kind": "fact",
                    "fact": {
                        "key": fact["key"],
                        "value": fact["value"],
                        "source_quote": fact["source_quote"],
                        "captured_at": fact["captured_at"],
                        "confidence": fact["confidence"],
                        "is_new_this_session": True,
                    },
                }

        if (
            updated_state.get("gate_flipped_to_commercial")
            or is_active_frustrated != prior_was_frustrated
        ):
            yield {"kind": "gate"}

        for rec in list_pending_confirmations(customer_id=norm_cust):
            if rec.confirmation_id not in already_emitted:
                already_emitted.add(rec.confirmation_id)
                emitted_conf_ids.append(rec.confirmation_id)
                yield {
                    "kind": "confirmation",
                    "confirmation": _confirmation_to_view(rec).model_dump(),
                }
        updated_state["emitted_confirmation_ids"] = emitted_conf_ids

        if not greeting_only:
            schedule_background_extraction(
                customer_id=norm_cust,
                customer_message=message,
                working_facts=new_working,
            )

        yield {"kind": "done"}

    async def get_network_data(
        self, customer_id: str, session_id: str | None = None
    ) -> NetworkDataView:
        """Return live OSS Network Data for ``customer_id`` immediately on load."""
        norm_cust = customer_id.strip().upper()
        store = get_profile_store()
        customer = store.get_customer(norm_cust)
        if customer is None:
            raise KeyError(norm_cust)
        cdp_pii = store.get_cdp_display_fields(norm_cust)
        address_str = cdp_pii.get("address") or customer["postcode_area"]
        session_state = await self._load_session_state(norm_cust, session_id)
        return self._build_network_data_view(customer, address_str, session_state)

    async def get_context(
        self, customer_id: str, session_id: str | None = None
    ) -> CustomerContextView:
        """Build the complete 4-panel enterprise view for ``customer_id`` + ``session_id``."""
        norm_cust = customer_id.strip().upper()
        store = get_profile_store()
        customer = store.get_customer(norm_cust)
        if customer is None:
            raise KeyError(norm_cust)

        cdp_pii = store.get_cdp_display_fields(norm_cust)
        session_state = await self._load_session_state(norm_cust, session_id)
        session_facts = read_working_facts(session_state, norm_cust)
        merged = merge_context_facts(customer.get("context_facts", []), session_facts)
        initial_keys = set(customer.get("initial_fact_keys", []))

        fact_views = [
            ContextFact(
                key=f["key"],
                value=f["value"],
                source_quote=f["source_quote"],
                captured_at=f["captured_at"],
                confidence=float(f["confidence"]),
                is_new_this_session=(
                    f.get("source_layer") == "session" or f["key"] not in initial_keys
                ),
            )
            for f in merged
        ]
        fact_by_key = {fv.key: fv for fv in fact_views}

        context_slots: list[ContextSlotView] = []
        for group_name, keys in CONTEXT_SLOT_GROUPS:
            for key in keys:
                fv = fact_by_key.get(key)
                if fv is not None:
                    context_slots.append(
                        ContextSlotView(
                            group=group_name,
                            key=key,
                            populated=True,
                            value=fv.value,
                            source_quote=fv.source_quote,
                            is_new_this_session=fv.is_new_this_session,
                        )
                    )
                else:
                    context_slots.append(
                        ContextSlotView(
                            group=group_name,
                            key=key,
                            populated=False,
                        )
                    )

        raw_open_fault = customer.get("open_fault")
        resolved_in_session = is_session_fault_resolved(session_state, norm_cust)
        open_fault = None if resolved_in_session else raw_open_fault

        fault_history_raw = list(customer.get("fault_history", []))
        if open_fault is not None:
            ticket_status: Literal["Open", "Resolved", "None"] = "Open"
            ticket_code = str(open_fault.get("fault_code"))
            ticket_raised = str(open_fault.get("raised_at") or "")
        elif resolved_in_session or fault_history_raw:
            ticket_status = "Resolved"
            latest_fh = fault_history_raw[-1] if fault_history_raw else {}
            ticket_code = latest_fh.get("fault_code")
            ticket_raised = latest_fh.get("resolved_at")
        else:
            ticket_status = "None"
            ticket_code = None
            ticket_raised = None

        gate = evaluate_service_state_gate(
            customer_id=norm_cust,
            session_state=session_state,
            user_message=str(session_state.get("latest_user_message") or ""),
        )
        matched_raw = compute_matched_offers_view(
            norm_cust,
            session_state=session_state,
            gate_open=gate.allowed,
        )
        matched_views = [MatchedOfferView.model_validate(m) for m in matched_raw]

        ref_iso = str(customer.get("generated_at", "2026-12-21T06:00:00Z"))
        ref_dt = _parse_iso_utc(ref_iso)
        cat_by_id = {o["offer_id"]: o for o in load_offer_catalogue()}

        offer_history_raw = list(customer.get("offer_history", []))
        offer_history_views: list[OfferHistoryItemView] = []
        latest_status_by_offer: dict[str, str] = {}
        for item in offer_history_raw:
            oid = str(item.get("offer_id", ""))
            st = (
                "accepted"
                if str(item.get("status", "")).lower() in {"accepted", "confirmed"}
                else "declined"
            )
            offered_at = str(item.get("offered_at", ""))
            in_cooldown = False
            if st == "declined":
                try:
                    days_ago = (ref_dt - _parse_iso_utc(offered_at)).days
                    in_cooldown = days_ago <= DECLINE_COOLDOWN_DAYS
                except ValueError:
                    in_cooldown = True
            latest_status_by_offer[oid] = st
            ch_raw = str(item.get("channel", "chat")).lower()
            ch: Literal["chat", "email", "app"] = (
                ch_raw if ch_raw in {"chat", "email", "app"} else "chat"  # type: ignore[assignment]
            )
            offer_history_views.append(
                OfferHistoryItemView(
                    offer_id=oid,
                    offer_name=str(
                        item.get("offer_name")
                        or cat_by_id.get(oid, {}).get("name", oid)
                    ),
                    monthly_cost_gbp=float(
                        item.get(
                            "monthly_cost_gbp",
                            cat_by_id.get(oid, {}).get("monthly_cost_gbp", 0.0),
                        )
                    ),
                    offered_at=offered_at,
                    channel=ch,
                    status=st,  # type: ignore[arg-type]
                    in_cooldown=in_cooldown,
                    reason=str(item.get("reason", "")),
                )
            )
        offer_history_views.sort(key=lambda x: x.offered_at, reverse=True)

        active_addons: list[ActiveAddonView] = []
        for oid, st in sorted(latest_status_by_offer.items()):
            if st == "accepted" and oid != "contract_renewal":
                ometa = cat_by_id.get(oid, {})
                active_addons.append(
                    ActiveAddonView(
                        offer_id=oid,
                        name=str(ometa.get("name", oid)),
                        monthly_cost_gbp=float(ometa.get("monthly_cost_gbp", 0.0)),
                    )
                )

        accepted_count = sum(1 for h in offer_history_views if h.status == "accepted")
        declined_count = sum(1 for h in offer_history_views if h.status == "declined")

        raw_sent = list(session_state.get("sentiment_history") or [])
        sent_views = [SentimentTurnView.model_validate(s) for s in raw_sent]
        current_sent = sent_views[-1].label if sent_views else None
        current_sent_score = sent_views[-1].score if sent_views else None
        sent_trend_dir, sent_trend_lbl = compute_sentiment_trend(raw_sent)

        plan = customer["plan"]
        days_left = _days_until(customer["contract_end_date"], ref_iso)
        service_actions = [
            _action_to_view(a) for a in list_active_service_actions(norm_cust)
        ]
        address_str = cdp_pii.get("address") or customer["postcode_area"]

        cdp_view = UnifiedCustomerDataView(
            display_name=customer["display_name"],
            customer_id=norm_cust,
            address=address_str,
            postcode_area=customer["postcode_area"],
            customer_since=customer["customer_since"],
            marketing_consent=bool(customer.get("marketing_consent", True)),
            contact_phone=cdp_pii.get("contact_phone", ""),
            contact_email=cdp_pii.get("contact_email", ""),
            plan_name=plan["name"],
            monthly_fee_gbp=float(plan.get("monthly_cost_gbp", 0.0)),
            tier_label=f"Tier {plan.get('tier_rank', 1)} of 4",
            contract_end_date=customer["contract_end_date"],
            days_until_contract_end=days_left,
            equipment=["Nimbus Hub 4", "Nimbus Fibre ONT"],
            active_addons=active_addons,
            current_ticket_status=ticket_status,
            current_ticket_code=ticket_code,
            current_ticket_raised_at=ticket_raised,
            active_service_actions=service_actions,
            fault_history=[
                FaultHistoryItemView.model_validate(fh)
                for fh in reversed(fault_history_raw)
            ],
            current_sentiment=current_sent,
            current_sentiment_score=current_sent_score,
            sentiment_trend=sent_trend_dir,
            sentiment_trend_label=sent_trend_lbl,
            sentiment_history=sent_views,
            populated_count=len(fact_views),
            total_slots=10,
            context_slots=context_slots,
        )

        network_view = self._build_network_data_view(
            customer, address_str, session_state
        )

        cvm_view = CvmView(
            mode=gate.mode,
            gate_open=gate.allowed,
            gate_reason=gate.reason_detail,
            marketing_consent=bool(customer.get("marketing_consent", True)),
            accepted_count=accepted_count,
            declined_count=declined_count,
            next_best_offers=matched_views,
            offer_history=offer_history_views,
        )

        return CustomerContextView(
            customer_id=norm_cust,
            display_name=customer["display_name"],
            plan_name=plan["name"],
            postcode_area=customer["postcode_area"],
            marketing_consent=bool(customer.get("marketing_consent", True)),
            open_fault_code=open_fault["fault_code"] if open_fault else None,
            offers_gate="open" if gate.allowed else "blocked",
            offers_gate_mode=gate.mode,
            offers_gate_reason=gate.reason_detail,
            sop_checklist=get_sop_checklist(session_state),
            active_service_actions=service_actions,
            pending_confirmations=[
                _confirmation_to_view(r)
                for r in list_pending_confirmations(customer_id=norm_cust)
            ],
            facts=fact_views,
            matched_offers=matched_views,
            debug_routes_enabled=_debug_routes_enabled(),
            cdp=cdp_view,
            network_data=network_view,
            cvm=cvm_view,
        )

    async def resolve_fault_debug(
        self, customer_id: str, session_id: str | None = None
    ) -> CustomerContextView:
        """Demo-only helper simulating repair completion (syncs ticket, router & area OSS)."""
        norm_cust = customer_id.strip().upper()
        ok = get_profile_store().resolve_open_fault(
            norm_cust, resolution="demo_engineer_repair_completed"
        )
        if not ok:
            raise KeyError(norm_cust)
        self._resolved_area_overrides.add(norm_cust)
        if session_id:
            st = self._session_states.setdefault(session_id, {})
            mark_session_fault_resolved(st, norm_cust)
        return await self.get_context(norm_cust, session_id=session_id)

    def reset_demo_debug(self) -> None:
        """Demo-only helper resetting SQLite profiles, confirmations, and UI overrides."""
        get_profile_store().reset_all()
        clear_pending_confirmations()
        self._session_states.clear()
        self._resolved_area_overrides.clear()

    async def confirm_action(
        self, confirmation_id: str, decision: ConfirmationDecision
    ) -> PendingConfirmationView:
        """Commit or decline a pending customer confirmation via UI Confirm / Decline."""
        outcome, rec, _hint = resolve_confirmation(
            confirmation_id,
            confirmed=decision.confirmed,
            via_ui=True,
        )
        if outcome == "not_found" or rec is None:
            raise KeyError(confirmation_id)
        if (
            rec.kind == "offer"
            and rec.offer_id
            and outcome in {"confirmed", "declined"}
        ):
            get_profile_store().record_offer_action(
                rec.customer_id,
                rec.offer_id,
                status="accepted" if outcome == "confirmed" else "declined",
                channel="chat",
                reason=rec.reason,
            )
        return _confirmation_to_view(rec)


bridge = GuardianBridge()


@app.post("/chat")
async def chat(req: ChatRequest) -> StreamingResponse:
    """Stream the agent reply and side-channel telemetry events over SSE."""

    async def event_source() -> AsyncIterator[bytes]:
        try:
            async for payload in bridge.stream_reply(
                req.session_id, req.customer_id, req.message
            ):
                yield f"data: {json.dumps(payload)}\n\n".encode()
        except Exception:
            logger.exception("chat_stream_failed")
            err = {
                "kind": "error",
                "message": "Unable to complete reply. Check server logs.",
            }
            yield f"data: {json.dumps(err)}\n\n".encode()

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/context/{customer_id}", response_model=CustomerContextView)
async def get_context(
    customer_id: str, session_id: str | None = Query(default=None)
) -> CustomerContextView:
    try:
        return await bridge.get_context(customer_id, session_id=session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Unknown customer_id.") from exc


@app.get("/network/{customer_id}", response_model=NetworkDataView)
async def get_network(
    customer_id: str, session_id: str | None = Query(default=None)
) -> NetworkDataView:
    try:
        return await bridge.get_network_data(customer_id, session_id=session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Unknown customer_id.") from exc


@app.post(
    "/confirmations/{confirmation_id}",
    response_model=PendingConfirmationView,
)
async def confirm_pending(
    confirmation_id: str, decision: ConfirmationDecision
) -> PendingConfirmationView:
    """Step 2 of the two-step customer-confirmation gate via UI Confirm / Decline."""
    try:
        return await bridge.confirm_action(confirmation_id, decision)
    except KeyError as exc:
        raise HTTPException(
            status_code=404, detail="No such pending confirmation."
        ) from exc


@app.post("/debug/resolve-fault/{customer_id}", response_model=CustomerContextView)
async def debug_resolve_fault(
    customer_id: str, session_id: str | None = Query(default=None)
) -> CustomerContextView:
    """Demo-only helper: simulate repair completion across ticket, router, and area OSS."""
    if not _debug_routes_enabled():
        raise HTTPException(status_code=404, detail="Not found.")
    try:
        return await bridge.resolve_fault_debug(customer_id, session_id=session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Unknown customer_id.") from exc


@app.post("/debug/reset-demo")
async def debug_reset_demo() -> dict[str, str]:
    """Demo-only helper: reset local SQLite profiles, confirmations, and overrides."""
    if not _debug_routes_enabled():
        raise HTTPException(status_code=404, detail="Not found.")
    bridge.reset_demo_debug()
    return {"status": "reset"}


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8080)
