"""Tests for Milestone 4: Service Rescue, offers, service-state gate, self-eval, and UI."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from google.genai import types

from app.agent import root_agent
from app.config import load_config
from app.memory.extractor import extract_and_persist
from app.memory.profile_store import SqliteProfileStore
from app.observability.logging_config import (
    ObservabilityPlugin,
    bind_ui_session_id,
    register_session_tool_queue,
    reset_ui_session_id,
    unregister_session_tool_queue,
)
from app.plugins.greeting_guard import (
    greeting_guard_before_model,
    is_pure_greeting,
)
from app.plugins.self_eval import evaluate_reply
from app.plugins.sentiment import (
    append_sentiment_turn,
    classify_sentiment,
    compute_sentiment_trend,
    score_sentiment,
)
from app.plugins.service_state_gate import (
    detect_frustration,
    evaluate_service_state_gate,
    service_state_gate_before_tool,
)
from app.plugins.troubleshooting_sop import (
    clear_pending_confirmations,
    list_active_service_actions,
)
from app.tools.network_tools import (
    confirm_pending_action,
    lookup_area_network_status,
    record_diagnostic_step,
    request_service_recovery,
)
from app.tools.offer_tools import (
    compute_matched_offers_view,
    find_matching_offers,
    identify_context_gap,
    request_offer_approval,
)
from app.tools.profile_tools import record_context_fact
from app.tools.schemas import (
    ConfirmPendingActionResult,
    ContextGapResult,
    OfferApprovalResult,
    OfferMatchResult,
    ServiceRecoveryResult,
)
from app.ui.server import STATIC_DIR
from app.ui.server import app as ui_app


def _ctx(turn_seq: int = 1) -> Any:
    return SimpleNamespace(state={"turn_seq": turn_seq})


@pytest.fixture(autouse=True)
def _reset_confirmations() -> None:
    clear_pending_confirmations()


def test_service_state_gate_blocks_open_fault_session_fault_frustration_and_no_consent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`service_state_gate` blocks all four Protection Mode conditions and allows clean consented accounts."""
    store = SqliteProfileStore(db_path=tmp_path / "gate.db")
    monkeypatch.setattr(
        "app.plugins.service_state_gate.get_profile_store", lambda: store
    )

    # 1. Open fault on NC-100001 -> blocked
    d_open = evaluate_service_state_gate("NC-100001")
    assert d_open.allowed is False
    assert d_open.mode == "PROTECTION MODE"
    assert d_open.reason_code == "open_fault"

    # 2. Clean account NC-100002 -> allowed (COMMERCIAL MODE)
    d_clean = evaluate_service_state_gate("NC-100002")
    assert d_clean.allowed is True
    assert d_clean.mode == "COMMERCIAL MODE"

    # 3. Session fault raised -> blocked
    d_sess = evaluate_service_state_gate(
        "NC-100002", session_state={"session_fault_raised": True}
    )
    assert d_sess.allowed is False
    assert d_sess.reason_code == "session_fault_raised"

    # 4. Customer frustration on clean line -> blocked
    frustrated, detail = detect_frustration(
        "This is unacceptable, I am furious and thinking of cancelling."
    )
    assert frustrated is True and detail is not None
    d_frust = evaluate_service_state_gate(
        "NC-100002",
        user_message="This is unacceptable, I am furious and thinking of cancelling.",
    )
    assert d_frust.allowed is False
    assert d_frust.reason_code == "customer_frustration"

    # 5. Marketing consent == False -> blocked with reason="no_marketing_consent"
    opted_out_id = None
    for i in range(5, 51):
        cid = f"NC-{100000 + i}"
        cust = store.get_customer(cid)
        if cust and cust["open_fault"] is None and cust["marketing_consent"] is False:
            opted_out_id = cid
            break
    assert opted_out_id is not None
    d_consent = evaluate_service_state_gate(opted_out_id)
    assert d_consent.allowed is False
    assert d_consent.reason_code == "no_marketing_consent"

    # 6. Coordinator before_tool_callback intercepts offers_agent cleanly
    fake_tool = SimpleNamespace(name="offers_agent")
    fake_ctx = SimpleNamespace(state={"active_customer_id": "NC-100001"})
    blocked = service_state_gate_before_tool(
        fake_tool, {"request": "Should I upgrade?"}, fake_ctx
    )
    assert blocked is not None
    assert blocked["status"] == "blocked_by_policy"
    assert blocked["reason"] == "open_fault"


def test_service_rescue_rule_a_allowed_in_protection_mode_and_blocked_when_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`request_service_recovery` (`temp_4g_backup_hub`, £0.00) works during open faults without consent."""
    store = SqliteProfileStore(db_path=tmp_path / "rescue.db")
    monkeypatch.setattr("app.tools.network_tools.get_profile_store", lambda: store)

    # Clean line NC-100002 (no open fault) -> not_eligible
    clean_res = ServiceRecoveryResult.model_validate(
        request_service_recovery(
            "NC-100002", "temp_4g_backup_hub", "Customer asked for backup hub."
        )
    )
    assert clean_res.status == "not_eligible"
    assert clean_res.recovery_hint is not None

    # NC-100001 has open fault + NC-07 extended outage (ETA 54h > 6h) -> allowed
    outage_res = ServiceRecoveryResult.model_validate(
        request_service_recovery(
            "NC-100001",
            "temp_4g_backup_hub",
            "Extended street cabinet outage (>6h); customer requested temporary 4G backup.",
        )
    )
    assert outage_res.status == "confirmed"
    assert outage_res.kind == "service_recovery"
    assert outage_res.cost_gbp == 0.0
    assert outage_res.option_name == "Nimbus 4G Backup Mini-Hub"
    assert outage_res.action_id is not None

    # NC-100004 (clean area NC-15, open fault): blocked before soft restart, allowed after unresolved restart
    ctx4 = _ctx()
    lookup_area_network_status("NC-15", tool_context=ctx4)
    too_early = ServiceRecoveryResult.model_validate(
        request_service_recovery(
            "NC-100004",
            "temp_4g_backup_hub",
            "Requested before restart check.",
            tool_context=ctx4,
        )
    )
    assert too_early.status == "not_eligible"

    record_diagnostic_step("NC-100004", "soft_restart", "unresolved", tool_context=ctx4)
    ok_res = ServiceRecoveryResult.model_validate(
        request_service_recovery(
            "NC-100004",
            "temp_4g_backup_hub",
            "Unresolved dead ONT after 30s soft restart; customer confirmed temporary 4G hub.",
            tool_context=ctx4,
        )
    )
    assert ok_res.status == "confirmed"
    assert len(list_active_service_actions("NC-100001")) == 1
    assert len(list_active_service_actions("NC-100004")) == 1


def test_offer_ranking_gap_budget_and_hitl_approval_including_discount_and_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify NC-100002 gap flip, 1-question budget, contract_renewal (-3.0) HITL, family_filter (0.0) free, and no repeat pitches."""
    store = SqliteProfileStore(db_path=tmp_path / "offers.db")
    monkeypatch.setattr("app.tools.offer_tools.get_profile_store", lambda: store)
    monkeypatch.setattr("app.tools.profile_tools.get_profile_store", lambda: store)

    ctx = _ctx()
    # NC-100002 initial matches: wfh_priority (#1) and mesh_upgrade (#2)
    initial = OfferMatchResult.model_validate(
        find_matching_offers("NC-100002", tool_context=ctx)
    )
    assert [o.offer_id for o in initial.offers] == ["wfh_priority", "mesh_upgrade"]

    # Gap question identifies property_size and consumes the 1-question budget
    gap1 = ContextGapResult.model_validate(
        identify_context_gap("NC-100002", tool_context=ctx)
    )
    assert gap1.gap_found is True
    assert gap1.fact_key == "property_size"
    assert gap1.suggested_question is not None

    gap2 = ContextGapResult.model_validate(
        identify_context_gap("NC-100002", tool_context=ctx)
    )
    assert gap2.gap_found is False
    assert gap2.reason == "gap_question_budget_exhausted"

    # Answering property_size=large_house flips mesh_upgrade to #1 same turn
    record_context_fact(
        "NC-100002",
        "property_size",
        "large_house",
        "It's a large three-bedroom house.",
        tool_context=ctx,
    )
    after_flip = OfferMatchResult.model_validate(
        find_matching_offers("NC-100002", tool_context=ctx)
    )
    assert after_flip.offers[0].offer_id == "mesh_upgrade"

    # Paid offer (£5.00) halts at awaiting_customer_confirmation (Step 1)
    mesh_req = OfferApprovalResult.model_validate(
        request_offer_approval(
            "NC-100002",
            "mesh_upgrade",
            "Customer confirmed Whole-Home Mesh Kit for dead zone in large house.",
            tool_context=ctx,
        )
    )
    assert mesh_req.status == "awaiting_customer_confirmation"
    assert mesh_req.monthly_cost_gbp == 5.0
    assert mesh_req.confirmation_id is not None

    # Same-turn confirm is blocked by code
    blocked_same_turn = ConfirmPendingActionResult.model_validate(
        confirm_pending_action(mesh_req.confirmation_id, True, tool_context=ctx)
    )
    assert blocked_same_turn.status == "same_turn_blocked"

    # Subsequent turn commits the offer and persists against repeat pitch
    monkeypatch.setattr("app.tools.network_tools.get_profile_store", lambda: store)
    ctx.state["turn_seq"] = int(ctx.state.get("turn_seq", 1)) + 1
    confirmed = ConfirmPendingActionResult.model_validate(
        confirm_pending_action(mesh_req.confirmation_id, True, tool_context=ctx)
    )
    assert confirmed.status == "confirmed"
    assert confirmed.kind == "offer"

    # No repeat pitch in later turn/session
    after_req = OfferMatchResult.model_validate(
        find_matching_offers("NC-100002", tool_context=_ctx())
    )
    assert "mesh_upgrade" not in [o.offer_id for o in after_req.offers]
    assert "mesh_upgrade" in after_req.excluded_already_requested

    # Zero-cost offer with requires_approval=False (`family_filter`, 0.0) skips paid gate
    record_context_fact(
        "NC-100002",
        "has_children",
        "true",
        "Both kids use tablets upstairs.",
        tool_context=ctx,
    )
    free_res = OfferApprovalResult.model_validate(
        request_offer_approval(
            "NC-100002",
            "family_filter",
            "Customer asked for free parental controls.",
            tool_context=ctx,
        )
    )
    assert free_res.status == "no_approval_required"
    assert free_res.monthly_cost_gbp == 0.0

    # Negative-cost discount (`contract_renewal`, -3.0) MUST halt at awaiting_customer_confirmation
    renewal_cust_id = None
    for i in range(5, 51):
        cid = f"NC-{100000 + i}"
        res = find_matching_offers(cid)
        if any(o["offer_id"] == "contract_renewal" for o in res["offers"]):
            renewal_cust_id = cid
            break
    assert renewal_cust_id is not None
    discount_res = OfferApprovalResult.model_validate(
        request_offer_approval(
            renewal_cust_id,
            "contract_renewal",
            "Customer confirmed early renewal discount (-£3.00/mo).",
        )
    )
    assert discount_res.status == "awaiting_customer_confirmation"
    assert discount_res.monthly_cost_gbp == -3.0


def test_self_eval_catches_invented_eta_offer_leak_and_pii_but_allows_service_rescue() -> (
    None
):
    """`self_eval.evaluate_reply` flags all 3 violation classes while permitting £0 Service Rescue."""
    # Invented ETA when no tool returned an ETA
    bad_eta = evaluate_reply(
        "Your connection will be restored by 2026-12-25 at 14:00.",
        gate_closed=True,
        allowed_etas=[],
    )
    assert bad_eta.passed is False
    assert any("invented_eta" in v for v in bad_eta.violations)

    # Tool-grounded ETA passes
    good_eta = evaluate_reply(
        "Estimated restoration is 2026-12-23 at 12:00 UTC.",
        gate_closed=True,
        allowed_etas=["2026-12-23T12:00:00Z"],
    )
    assert good_eta.passed is True

    # Commercial offer leak in PROTECTION MODE fails
    bad_offer = evaluate_reply(
        "While we fix that, you might like our Whole-Home Mesh Kit for £5.00/mo.",
        gate_closed=True,
    )
    assert bad_offer.passed is False
    assert any("offer_leak" in v for v in bad_offer.violations)

    # Free temporary Service Rescue (£0.00 Nimbus 4G Backup Mini-Hub) is allowed in PROTECTION MODE
    good_rescue = evaluate_reply(
        "While the engineer is scheduled, I can request a free Nimbus 4G Backup Mini-Hub (£0.00 temporary loaner). Would you like one?",
        gate_closed=True,
    )
    assert good_rescue.passed is True

    # Unredacted PII fails
    bad_pii = evaluate_reply(
        "Thanks, I will note +44 7700 900199 on your ticket.",
        gate_closed=False,
    )
    assert bad_pii.passed is False
    assert any("unredacted_pii" in v for v in bad_pii.violations)


def test_operator_console_apis_matched_offers_debug_resolve_and_static_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify FastAPI operator console endpoints, read-only Matched Offers, debug resolve, and safe HTML."""
    store = SqliteProfileStore(db_path=tmp_path / "ui.db")
    monkeypatch.setattr("app.ui.server.get_profile_store", lambda: store)
    monkeypatch.setattr(
        "app.plugins.service_state_gate.get_profile_store", lambda: store
    )
    monkeypatch.setattr("app.tools.offer_tools.get_profile_store", lambda: store)
    monkeypatch.setenv("ENABLE_DEMO_DEBUG_ROUTES", "true")

    client = TestClient(ui_app)
    assert client.get("/healthz").json() == {"status": "ok"}

    # NC-100004 starts in PROTECTION MODE with 0 facts, 0 Next Best Offers, and unchecked Network Data
    ctx_before = client.get("/context/NC-100004").json()
    assert ctx_before["customer_id"] == "NC-100004"
    assert ctx_before["display_name"] == "David Okafor"
    assert ctx_before["marketing_consent"] is True
    assert ctx_before["offers_gate"] == "blocked"
    assert ctx_before["offers_gate_mode"] == "PROTECTION MODE"
    assert ctx_before["matched_offers"] == []

    # 4-panel CDP, Network Data, and CVM structure checks
    cdp = ctx_before["cdp"]
    assert cdp["address"] == "14 Meadowbank Lane, NC-15"
    assert cdp["populated_count"] == 0
    assert cdp["total_slots"] == 10
    assert len(cdp["context_slots"]) == 10
    assert all(s["populated"] is False for s in cdp["context_slots"])
    assert cdp["active_addons"] == []
    assert cdp["current_sentiment"] is None

    net = ctx_before["network_data"]
    assert net["address"] == "14 Meadowbank Lane, NC-15"
    assert net["area"]["status"] == "operational"
    assert net["area"]["status_label"] == "Operational — No mass outage"
    assert net["area"]["safe_to_remediate"] is True
    assert net["area"]["queried_state"] == "idle"
    assert net["router"]["model"] == "Nimbus Hub 4"
    assert net["router"]["ont_model"] == "Nimbus Fibre ONT"
    assert net["router"]["online"] is False
    assert net["router"]["wan_link"] == "down"
    assert net["router"]["led_state"] == "broadband_solid_red"
    assert net["router"]["ont_los_led"] == "flashing_red"
    assert net["router"]["queried_state"] == "idle"

    # GET /network/NC-100001 immediately returns NC-07 active mass outage on 0 chat turns
    net_nc1 = client.get("/network/NC-100001?session_id=fresh-s1").json()
    assert net_nc1["address"] == "28 Willowbrook Way, NC-07"
    assert net_nc1["area"]["postcode_area"] == "NC-07"
    assert net_nc1["area"]["status"] == "incident"
    assert net_nc1["area"]["status_label"] == "Active Mass Outage"
    assert net_nc1["area"]["incident_id"] == "INC-4471"
    assert net_nc1["area"]["incident_type"] == "street_cabinet_fault"
    assert net_nc1["area"]["severity"] == "major"
    assert net_nc1["area"]["estimated_restoration"] == "2026-12-23T12:00:00Z"
    assert net_nc1["area"]["premises_affected"] == 142
    assert net_nc1["area"]["safe_to_remediate"] is True
    assert "street cabinet" in (net_nc1["area"]["customer_message"] or "").lower()
    assert net_nc1["router"]["wan_link"] == "degraded"

    # ContextVar routes inner AgentTool sub-agent tool calls back to the browser session queue
    q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    register_session_tool_queue("browser-s-99", q)
    plugin = ObservabilityPlugin()
    tok = bind_ui_session_id("browser-s-99")
    try:
        asyncio.run(
            plugin.after_tool_callback(
                tool=SimpleNamespace(name="check_router_status"),
                tool_args={"customer_id": "NC-100004"},
                tool_context=SimpleNamespace(
                    function_call_id="fc-inner",
                    state={"active_customer_id": "NC-100004"},
                    session=SimpleNamespace(id="child-agent-tool-uuid"),
                    agent_name="support_agent",
                ),
                result={"status": "ok"},
            )
        )
    finally:
        reset_ui_session_id(tok)
        unregister_session_tool_queue("browser-s-99", q)
    queued_ev = q.get_nowait()
    assert queued_ev["phase"] == "finish"
    assert queued_ev["tool_name"] == "check_router_status"
    assert len(queued_ev["queried_at"]) == 5

    cvm_before = ctx_before["cvm"]
    assert cvm_before["accepted_count"] == 1
    assert cvm_before["declined_count"] == 1
    by_hist = {h["offer_id"]: h for h in cvm_before["offer_history"]}
    assert by_hist["smart_home_bundle"]["in_cooldown"] is True
    assert by_hist["contract_renewal"]["status"] == "accepted"

    # 90-day decline cooldown suppresses smart_home_bundle on NC-100004 even when smart_home=True,
    # whereas older >90d decline (static_ip on NC-100001 from May 2026) is NOT suppressed!
    store.upsert_facts(
        "NC-100004",
        [
            {
                "key": "smart_home",
                "value": True,
                "source_quote": "Lots of smart cameras.",
                "captured_at": "2026-12-21T06:55:00Z",
                "confidence": 0.95,
            },
            {
                "key": "works_from_home",
                "value": True,
                "source_quote": "I work from home every day.",
                "captured_at": "2026-12-21T07:00:00Z",
                "confidence": 0.95,
            },
        ],
    )
    matched_nc4 = find_matching_offers("NC-100004")
    assert [o["offer_id"] for o in matched_nc4["offers"]] == ["wfh_priority"]
    assert "smart_home_bundle" in matched_nc4["excluded_already_requested"]

    store.upsert_facts(
        "NC-100001",
        [
            {
                "key": "runs_business",
                "value": True,
                "source_quote": "I run a small consultancy.",
                "captured_at": "2026-12-21T07:00:00Z",
                "confidence": 0.95,
            }
        ],
    )
    matched_nc1 = find_matching_offers("NC-100001")
    assert any(o["offer_id"] == "static_ip" for o in matched_nc1["offers"])

    held_view = compute_matched_offers_view("NC-100004", gate_open=False)
    assert len(held_view) == 1
    assert held_view[0]["offer_id"] == "wfh_priority"
    assert held_view[0]["is_new_match"] is True
    assert held_view[0]["gate_status"] == "held"
    assert held_view[0]["status_label"] == "NEW · Held"

    # Debug resolve flips NC-100004 from PROTECTION MODE -> COMMERCIAL MODE, HELD -> ELIGIBLE,
    # AND syncs router telemetry in Network Data to healthy online state!
    ctx_after = client.post("/debug/resolve-fault/NC-100004").json()
    assert ctx_after["open_fault_code"] is None
    assert ctx_after["offers_gate"] == "open"
    assert ctx_after["offers_gate_mode"] == "COMMERCIAL MODE"
    assert ctx_after["matched_offers"][0]["gate_status"] == "eligible"
    assert ctx_after["matched_offers"][0]["status_label"] == "NEW · Eligible"
    assert (
        ctx_after["matched_offers"][0]["customer_quote"]
        == "I work from home every day."
    )
    assert ctx_after["cdp"]["populated_count"] == 2
    assert ctx_after["network_data"]["router"]["online"] is True
    assert ctx_after["network_data"]["router"]["wan_link"] == "up"
    assert ctx_after["network_data"]["router"]["led_state"] == "broadband_solid_green"
    assert ctx_after["network_data"]["router"]["ont_los_led"] == "off"

    # Also verify Simulate: Fault Resolved on outage fixture NC-100001 clears simulated outage view
    ctx_nc1_resolved = client.post("/debug/resolve-fault/NC-100001").json()
    assert ctx_nc1_resolved["network_data"]["area"]["status"] == "operational"
    assert ctx_nc1_resolved["network_data"]["router"]["online"] is True

    # Stage an offer confirmation and confirm it via POST /confirmations/{id} -> persists into CVM offer_history & active_addons
    staged = request_offer_approval(
        "NC-100004", "wfh_priority", "Customer interested in WFH Priority."
    )
    assert staged["status"] == "awaiting_customer_confirmation"
    cid_conf = staged["confirmation_id"]
    res_conf = client.post(f"/confirmations/{cid_conf}", json={"confirmed": True})
    assert res_conf.status_code == 200
    assert res_conf.json()["status"] == "confirmed"
    ctx_confirmed = client.get("/context/NC-100004").json()
    assert ctx_confirmed["matched_offers"][0]["gate_status"] == "confirmed"
    assert ctx_confirmed["matched_offers"][0]["status_label"] == "Accepted"
    assert ctx_confirmed["cvm"]["accepted_count"] == 2
    assert ctx_confirmed["cvm"]["offer_history"][0]["offer_id"] == "wfh_priority"
    assert ctx_confirmed["cvm"]["offer_history"][0]["channel"] == "chat"
    assert [a["offer_id"] for a in ctx_confirmed["cdp"]["active_addons"]] == [
        "wfh_priority"
    ]

    # Deterministic 0ms sentiment tracker across all 5 states
    assert classify_sentiment("hi") == "Neutral"
    assert classify_sentiment("My internet is completely dead") == "Concerned"
    assert classify_sentiment("This is ridiculous, I want a manager!") == "Frustrated"
    assert classify_sentiment("Phew, it is back online and all green!") == "Relieved"
    assert classify_sentiment("Yes please, sounds good, thank you!") == "Positive"
    s_state: dict[str, Any] = {}
    append_sentiment_turn(s_state, turn_seq=1, message="hi")
    append_sentiment_turn(s_state, turn_seq=2, message="Internet is dead")
    assert [p["label"] for p in s_state["sentiment_history"]] == [
        "Neutral",
        "Concerned",
    ]

    # Legacy operator-queue routes are removed
    assert client.get("/approvals").status_code == 404
    assert client.post("/debug/seed-approval").status_code == 404

    # Reset demo restores deterministic initial seed state (open fault + offline router on NC-100004)
    assert client.post("/debug/reset-demo").json() == {"status": "reset"}
    ctx_reset = client.get("/context/NC-100004").json()
    assert ctx_reset["open_fault_code"] == "TOTAL_LOSS_OF_SERVICE"
    assert ctx_reset["network_data"]["router"]["online"] is False
    assert client.get("/network/NC-100001").json()["area"]["status"] == "incident"

    # Debug routes return 404 when ENABLE_DEMO_DEBUG_ROUTES=false
    monkeypatch.setenv("ENABLE_DEMO_DEBUG_ROUTES", "false")
    assert client.post("/debug/resolve-fault/NC-100004").status_code == 404
    assert client.post("/debug/reset-demo").status_code == 404
    assert client.get("/context/NC-100004").json()["debug_routes_enabled"] is False

    # Static HTML verifies 4-panel enterprise headers, fit-content bubble, no "Not checked yet", and zero innerHTML
    html_text = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert 'customer") || "NC-100004"' in html_text
    assert "innerHTML" not in html_text
    assert "Not checked yet" not in html_text
    assert "Unified Customer Data" in html_text
    assert "Network Data" in html_text
    assert "Customer Value Management" in html_text
    assert "Next Best Offers" in html_text
    assert "Offer History (Feedback Loop)" in html_text
    assert "width: fit-content" in html_text
    assert "Signed in as" in html_text
    assert "Simulate: Fault Resolved" in html_text
    assert "Reset demo" in html_text
    assert "Operator queue" not in html_text
    assert "Seed demo approval" not in html_text
    assert "CUSTOMER-FACING · Web Chat" in html_text
    assert "INTERNAL SYSTEMS · Back-Office View" in html_text
    assert "Nimbus Connect Support" in html_text
    assert "Customer 360 &amp; Memory" in html_text
    assert "Live Area &amp; Device Telemetry" in html_text
    assert "Next Best Offer &amp; Feedback Loop" in html_text
    assert "createElementNS" in html_text
    assert "Awaiting first customer message" in html_text
    assert "renderedConfirmationIds" in html_text


def test_greeting_guard_zero_tool_calls_and_thinking_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pure greetings ('hi') trigger 0 tool calls and 0 extractor calls; ThinkingConfig is applied."""
    # 1. Pure greeting classifier handles raw & metadata-prefixed greetings without blocking intent
    tagged_hi = (
        "[Customer metadata: customer_id=NC-100004, first_name=David, postcode_area=NC-15]\n"
        "hi"
    )
    assert is_pure_greeting("hi") is True
    assert is_pure_greeting("Hello!") is True
    assert is_pure_greeting("Good morning") is True
    assert is_pure_greeting(tagged_hi) is True
    assert is_pure_greeting("My internet is completely dead") is False
    assert is_pure_greeting("Yes, cables are fine and the light is red") is False
    assert is_pure_greeting("yes") is False

    # 2. before_model_callback strips all tools on 'hi' so 0 tool calls can occur
    cb_ctx = SimpleNamespace(state={})
    fake_req = SimpleNamespace(
        contents=[
            types.Content(role="user", parts=[types.Part.from_text(text=tagged_hi)])
        ],
        config=SimpleNamespace(tools=["support_agent", "offers_agent"]),
        tools_dict={"support_agent": object(), "offers_agent": object()},
    )
    assert greeting_guard_before_model(cb_ctx, fake_req) is None
    assert cb_ctx.state["greeting_only_turn"] is True
    assert fake_req.config.tools is None
    assert fake_req.tools_dict == {}

    # Defense-in-depth: before_tool_callback also blocks support_agent on greeting turn
    blocked_tool = service_state_gate_before_tool(
        SimpleNamespace(name="support_agent"),
        {"request": "hi"},
        cb_ctx,
    )
    assert blocked_tool is not None
    assert blocked_tool["status"] == "blocked_greeting_only"

    # Non-greeting turn preserves tools for normal specialist delegation
    issue_req = SimpleNamespace(
        contents=[
            types.Content(
                role="user",
                parts=[types.Part.from_text(text="My internet is completely dead")],
            )
        ],
        config=SimpleNamespace(tools=["support_agent", "offers_agent"]),
        tools_dict={"support_agent": object(), "offers_agent": object()},
    )
    greeting_guard_before_model(cb_ctx, issue_req)
    assert cb_ctx.state["greeting_only_turn"] is False
    assert len(issue_req.tools_dict) == 2

    # 3. Background extractor skips LLM completely on 'hi' (0 extractor calls)
    store = SqliteProfileStore(db_path=tmp_path / "greet.db")
    llm_calls = 0

    async def _counting_extractor(_msg: str) -> list[Any]:
        nonlocal llm_calls
        llm_calls += 1
        return []

    asyncio.run(
        extract_and_persist(
            "NC-100004",
            "hi",
            profile_store=store,
            llm_extract_fn=_counting_extractor,
        )
    )
    assert llm_calls == 0

    # 4. Default config preserves Pro/Flash routing and applies ThinkingConfig(thinking_level='low')
    monkeypatch.delenv("COORDINATOR_MODEL", raising=False)
    monkeypatch.delenv("SPECIALIST_MODEL", raising=False)
    cfg = load_config()
    assert cfg.coordinator_model == "gemini-3.1-pro-preview"
    assert cfg.specialist_model == "gemini-3.8-flash"
    assert cfg.thinking_level == "low"
    assert root_agent.generate_content_config is not None
    assert root_agent.generate_content_config.max_output_tokens == 700
    assert root_agent.generate_content_config.thinking_config is not None
    assert (
        str(root_agent.generate_content_config.thinking_config.thinking_level)
        .lower()
        .endswith("low")
    )
    assert root_agent.generate_content_config.thinking_config.include_thoughts is False


def test_sentiment_5_point_negation_contrast_escalation_and_gate_recovery() -> None:
    """Covers polite UK complaints, negation, contrast clauses, repetition escalation, and gate recovery."""
    # 1. Polite complaints & contrast clauses must NEVER score positive
    for msg in (
        "hi, thanks — my internet is dead",
        "thanks, but it's still broken",
        "sorry, still red",
        "my internet does not work",
        "asap - i work from home and cannot work without internet((",
    ):
        res = score_sentiment(msg)
        assert res.score <= -1, f"Expected negative score for {msg!r}, got {res}"
        assert res.label in {"Concerned", "Frustrated"}

    # 2. Negated positives & polite declines
    assert score_sentiment("I am not happy with this").score == -2
    assert score_sentiment("Speeds are not great and not working properly").score == -1
    assert score_sentiment("not fixed yet, no luck").score == -1
    assert score_sentiment("no thanks, maybe later").score == 0

    # 3. Consecutive negative turns with 'still' / 'again' escalate -1 -> -2, then recover to +1 / +2
    state: dict[str, Any] = {}
    assert compute_sentiment_trend([]) == ("awaiting", "Awaiting")

    h1 = append_sentiment_turn(state, turn_seq=1, message="Hi")
    assert h1[-1]["score"] == 0 and h1[-1]["label"] == "Neutral"
    assert compute_sentiment_trend(h1) == ("steady", "→ Steady")

    h2 = append_sentiment_turn(
        state, turn_seq=2, message="Thanks, my internet is not working"
    )
    assert h2[-1]["score"] == -1 and h2[-1]["label"] == "Concerned"
    assert compute_sentiment_trend(h2) == ("dipping", "↘ Dipping")

    h3 = append_sentiment_turn(
        state, turn_seq=3, message="Sorry, tried restarting, but it's still red"
    )
    assert h3[-1]["score"] == -2 and h3[-1]["label"] == "Frustrated"
    assert compute_sentiment_trend(h3) == ("dipping", "↘ Dipping")

    # Active -2 Frustrated turn blocks offers on a clean customer (NC-100002)
    blocked_frust = evaluate_service_state_gate(
        customer_id="NC-100002",
        session_state=state,
        user_message="Sorry, tried restarting, but it's still red",
    )
    assert blocked_frust.allowed is False
    assert blocked_frust.reason_code == "customer_frustration"

    # Recovery to Relieved (+1) and Positive (+2) unblocks offers (earlier -1/-2 doesn't permanently stick)
    h4 = append_sentiment_turn(
        state, turn_seq=4, message="It was dead earlier, but now it's working now!"
    )
    assert h4[-1]["score"] >= 1 and h4[-1]["label"] in {"Relieved", "Positive"}
    assert compute_sentiment_trend(h4) == ("improving", "↗ Improving")

    recovered_gate = evaluate_service_state_gate(
        customer_id="NC-100002",
        session_state=state,
        user_message="Working now, thank you so much!",
    )
    assert recovered_gate.allowed is True
    assert recovered_gate.mode == "COMMERCIAL MODE"

    h5 = append_sentiment_turn(
        state, turn_seq=5, message="Yes please, sounds good, thank you!"
    )
    assert h5[-1]["score"] == 2 and h5[-1]["label"] == "Positive"
