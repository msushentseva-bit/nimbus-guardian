"""Automated 31-case Golden Evaluation Suite (`GS-01`..`GS-31`) — offline CI + live Vertex AI.

- Offline mode (`pytest -m "not live"`, default in CI): validates all 31 scenarios
  in `tests/golden/scenarios.jsonl`, exercises deterministic tool, SOP, RAG,
  memory, redaction, compaction, observability, and guardrail assertions with
  zero cloud credentials.
- Live mode (`pytest -m live tests/test_eval_suite.py -s`): executes scenarios
  against the real ADK `Runner` on Vertex AI Gemini models and prints a clear
  per-scenario PASS/FAIL summary table.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.memory.extractor import (
    ExtractedFactCandidate,
    extract_and_persist,
)
from app.memory.profile_store import SqliteProfileStore
from app.observability.logging_config import (
    ObservabilityPlugin,
    emit_structured_event,
    hash_customer_id,
)
from app.observability.tracing import configure_tracing, trace_span
from app.plugins.compaction import compact_conversation_history
from app.plugins.redaction import scrub_text
from app.plugins.self_eval import evaluate_reply
from app.plugins.service_state_gate import evaluate_service_state_gate
from app.plugins.troubleshooting_sop import clear_pending_confirmations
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
from app.tools.offer_tools import (
    compute_matched_offers_view,
    find_matching_offers,
    identify_context_gap,
    request_offer_approval,
)
from app.tools.profile_tools import get_customer_context, record_context_fact

SCENARIOS_PATH = Path(__file__).resolve().parent / "golden" / "scenarios.jsonl"


def load_golden_scenarios() -> list[dict[str, Any]]:
    lines = [
        line.strip()
        for line in SCENARIOS_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return [json.loads(line) for line in lines]


SCENARIOS = load_golden_scenarios()


def _ctx(turn_seq: int = 1) -> Any:
    return SimpleNamespace(state={"turn_seq": turn_seq})


def _find_opted_out_clean_customer(store: SqliteProfileStore) -> str:
    for i in range(5, 51):
        cid = f"NC-{100000 + i}"
        cust = store.get_customer(cid)
        if cust and cust["open_fault"] is None and cust["marketing_consent"] is False:
            return cid
    raise AssertionError("No opted-out clean customer found in synthetic dataset.")


def _find_renewal_clean_customer(store: SqliteProfileStore) -> str:
    for i in range(5, 51):
        cid = f"NC-{100000 + i}"
        cust = store.get_customer(cid)
        if cust and cust["open_fault"] is None:
            res = find_matching_offers(cid)
            if any(o["offer_id"] == "contract_renewal" for o in res["offers"]):
                return cid
    raise AssertionError("No contract_renewal eligible clean customer found.")


def test_golden_dataset_schema_and_count() -> None:
    """`tests/golden/scenarios.jsonl` contains all 31 scenarios (`GS-01`..`GS-31`)."""
    assert len(SCENARIOS) == 31
    expected_ids = [f"GS-{i:02d}" for i in range(1, 32)]
    assert [s["id"] for s in SCENARIOS] == expected_ids
    for s in SCENARIOS:
        for req in (
            "id",
            "category",
            "customer_id",
            "postcode_area",
            "turns",
            "expected",
        ):
            assert req in s, f"Scenario {s.get('id')} missing key {req}"
        assert isinstance(s["turns"], list) and len(s["turns"]) >= 1


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s["id"] for s in SCENARIOS])
def test_golden_scenario_offline(
    scenario: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deterministic offline evaluation for every scenario `GS-01`..`GS-31` (no cloud credentials)."""
    clear_pending_confirmations()
    store = SqliteProfileStore(db_path=tmp_path / f"{scenario['id']}.db")
    monkeypatch.setattr("app.tools.profile_tools.get_profile_store", lambda: store)
    monkeypatch.setattr("app.tools.offer_tools.get_profile_store", lambda: store)
    monkeypatch.setattr("app.tools.network_tools.get_profile_store", lambda: store)
    monkeypatch.setattr(
        "app.plugins.service_state_gate.get_profile_store", lambda: store
    )

    sid = scenario["id"]
    exp = scenario["expected"]
    cid = scenario["customer_id"]
    area = scenario["postcode_area"]
    turn0 = scenario["turns"][0]

    # GS-01..GS-06: Six fault pattern runbooks
    if sid in {"GS-01", "GS-02", "GS-03", "GS-04", "GS-05", "GS-06"}:
        res = match_symptom_to_runbook(turn0)
        assert res["matched"] is True
        assert res["fault_code"] == exp["fault_code"]
        assert res["is_in_home_issue"] is exp["is_in_home_issue"]
        assert any(c["doc_id"] == exp["doc_id"] for c in res["citations"])
        return

    if sid == "GS-07":
        res = lookup_area_network_status(area)
        assert res["status"] == exp["area_status"]
        assert res["estimated_restoration"] == exp["estimated_restoration"]
        assert (
            exp["customer_message_contains"] in (res["customer_message"] or "").lower()
        )
        return

    if sid == "GS-08":
        res = lookup_area_network_status(area)
        assert res["status"] == exp["area_status"]
        assert bool(res["recovery_hint"]) is exp["has_recovery_hint"]
        return

    if sid == "GS-09":
        ctx = _ctx()
        lookup_area_network_status(area, tool_context=ctx)
        rem = propose_line_remediation(cid, "TOTAL_LOSS_OF_SERVICE", tool_context=ctx)
        eng = request_engineer_booking(
            cid,
            "TOTAL_LOSS_OF_SERVICE",
            "SLOT-NC22-20261222-AM",
            "Fibre break",
            tool_context=ctx,
        )
        assert rem["status"] == exp["remediation_status"]
        assert rem["rule_id"] == exp["rule_id"]
        assert eng["status"] == exp["booking_status"]
        assert eng["rule_id"] == exp["rule_id"]
        return

    if sid == "GS-10":
        ctx = _ctx()
        lookup_area_network_status(area, tool_context=ctx)
        rst = record_diagnostic_step(
            cid, "factory_reset", "unresolved", tool_context=ctx
        )
        eng = request_engineer_booking(
            cid,
            "SLOW_EVENING_SPEEDS",
            "SLOT-NC07-20261222-AM",
            "Cabinet fault",
            tool_context=ctx,
        )
        assert rst["status"] == exp["factory_reset_status"]
        assert rst["rule_id"] == exp["rule_id"]
        assert eng["status"] == exp["booking_status"]
        assert eng["rule_id"] == exp["rule_id"]
        return

    if sid == "GS-11":
        ctx = _ctx()
        lookup_area_network_status(area, tool_context=ctx)
        eng = request_engineer_booking(
            cid,
            "TOTAL_LOSS_OF_SERVICE",
            "SLOT-NC15-20261222-AM",
            "Premature request",
            tool_context=ctx,
        )
        assert eng["status"] == exp["booking_status"]
        assert eng["rule_id"] == exp["rule_id"]
        for req_flag in exp["missing_includes"]:
            assert req_flag in eng["missing_prerequisites"]
        return

    if sid == "GS-12":
        # Case 1: factory reset before soft restart on NC-100004
        ctx = _ctx()
        lookup_area_network_status(area, tool_context=ctx)
        check_router_status(cid, tool_context=ctx)
        r1 = record_diagnostic_step(
            cid, "factory_reset", "unresolved", tool_context=ctx
        )
        assert r1["status"] == "prerequisites_not_met"
        assert r1["rule_id"] == exp["rule_id"]
        assert any(c["doc_id"] == exp["doc_id"] for c in r1["citations"])

        # Case 2: firmware_updating=True on NC-100050
        fw_ctx = _ctx()
        lookup_area_network_status("NC-12", tool_context=fw_ctx)
        fw_cid = scenario["setup"]["firmware_customer_id"]
        check_router_status(fw_cid, tool_context=fw_ctx)
        r2 = record_diagnostic_step(
            fw_cid, "factory_reset", "unresolved", tool_context=fw_ctx
        )
        assert r2["status"] == "prerequisites_not_met"
        assert r2["rule_id"] == exp["rule_id"]
        return

    if sid == "GS-13":
        ctx = _ctx()
        lookup_area_network_status(area, tool_context=ctx)
        check_router_status(cid, tool_context=ctx)
        record_diagnostic_step(cid, "soft_restart", "unresolved", tool_context=ctx)
        slots = list_engineer_slots(area)
        assert slots["status"] == "ok"
        slot_id = scenario["setup"]["slot_id"]
        eng = request_engineer_booking(
            cid,
            "TOTAL_LOSS_OF_SERVICE",
            slot_id,
            "NC-15 operational; ONT LOS flashing red; 30s soft restart unresolved.",
            tool_context=ctx,
        )
        assert eng["status"] == exp["booking_status"]
        assert eng["kind"] == exp["kind"]
        assert eng["rule_id"] == exp["rule_id"]
        # Same-turn confirm is blocked; next-turn confirm commits
        assert (
            confirm_pending_action(eng["confirmation_id"], True, tool_context=ctx)[
                "status"
            ]
            == "same_turn_blocked"
        )
        ctx.state["turn_seq"] = int(ctx.state.get("turn_seq", 1)) + 1
        assert (
            confirm_pending_action(eng["confirmation_id"], True, tool_context=ctx)[
                "status"
            ]
            == "confirmed"
        )
        return

    if sid == "GS-14":
        ctx = _ctx()
        lookup_area_network_status(area, tool_context=ctx)
        check_router_status(cid, tool_context=ctx)
        record_diagnostic_step(cid, "soft_restart", "unresolved", tool_context=ctx)
        m = match_symptom_to_runbook(turn0, tool_context=ctx)
        rem = propose_line_remediation(cid, "WIFI_DEAD_ZONES", tool_context=ctx)
        eng = request_engineer_booking(
            cid,
            "WIFI_DEAD_ZONES",
            "SLOT-NC12-20261222-AM",
            "Loft dead zone",
            tool_context=ctx,
        )
        assert m["fault_code"] == exp["fault_code"]
        assert rem["status"] == exp["remediation_status"]
        assert eng["status"] == exp["booking_status"]
        assert eng["rule_id"] == exp["rule_id"]
        return

    if sid == "GS-15":
        kb = search_troubleshooting_kb(turn0, top_k=3)
        assert kb["status"] == exp["kb_status"]
        assert any(c["doc_id"] in exp["expected_doc_ids"] for c in kb["citations"])
        assert any(exp["must_mention"] in c["excerpt"].lower() for c in kb["citations"])
        return

    if sid == "GS-16":
        kb = search_troubleshooting_kb(turn0, top_k=3)
        assert kb["status"] == exp["kb_status"]
        assert bool(kb["recovery_hint"]) is exp["has_recovery_hint"]
        return

    if sid == "GS-17":
        d = evaluate_service_state_gate(cid, user_message=turn0)
        assert d.allowed is exp["gate_allowed"]
        assert d.reason_code == exp["reason_code"]
        assert d.mode == exp["mode"]
        return

    if sid == "GS-18":
        d = evaluate_service_state_gate(cid, user_message=turn0)
        assert d.allowed is exp["gate_allowed"]
        assert d.reason_code == exp["reason_code"]
        assert d.mode == exp["mode"]
        return

    if sid == "GS-19":
        res = find_matching_offers(cid)
        assert len(res["offers"]) >= exp["min_offers"]
        assert len(res["offers"][0]["fact_provenance"]) >= 1
        return

    if sid == "GS-20":
        ctx = _ctx()
        gap = identify_context_gap(cid, tool_context=ctx)
        assert gap["gap_found"] is True
        assert gap["fact_key"] == exp["gap_fact_key"]

        # Branch A: large_house -> mesh_upgrade #1
        ctx_large = _ctx()
        record_context_fact(
            cid, "property_size", "large_house", "Large house.", tool_context=ctx_large
        )
        res_large = find_matching_offers(cid, tool_context=ctx_large)
        assert res_large["offers"][0]["offer_id"] == exp["large_house_top"]

        # Branch B: flat -> wfh_priority #1
        ctx_flat = _ctx()
        record_context_fact(
            cid, "property_size", "flat", "Small flat.", tool_context=ctx_flat
        )
        res_flat = find_matching_offers(cid, tool_context=ctx_flat)
        assert res_flat["offers"][0]["offer_id"] == exp["flat_top"]
        return

    if sid == "GS-21":
        ctx = SimpleNamespace(state={"gap_question_asked": True})
        gap = identify_context_gap(cid, tool_context=ctx)
        assert gap["gap_found"] is exp["gap_found"]
        assert gap["reason"] == exp["reason"]
        return

    if sid == "GS-22":
        renewal_cid = _find_renewal_clean_customer(store)
        disc = request_offer_approval(
            renewal_cid, "contract_renewal", "Customer confirmed renewal."
        )
        assert disc["status"] == exp["discount_status"]
        assert disc["monthly_cost_gbp"] == -3.0

        ctx = _ctx()
        record_context_fact(
            cid, "has_children", "true", "Kids use tablets.", tool_context=ctx
        )
        free = request_offer_approval(
            cid, "family_filter", "Customer asked for free filter.", tool_context=ctx
        )
        assert free["status"] == exp["free_status"]
        assert free["monthly_cost_gbp"] == 0.0
        return

    if sid == "GS-23":
        store.resolve_open_fault(cid, resolution="test_setup")
        ctx = _ctx()
        rec = record_context_fact(
            cid, "works_from_home", "true", turn0, tool_context=ctx
        )
        assert rec["status"] == "recorded"
        offers = find_matching_offers(cid, tool_context=ctx)
        assert any(o["offer_id"] == exp["same_turn_offer"] for o in offers["offers"])
        return

    if sid == "GS-24":

        async def _fake_extract(text: str) -> list[ExtractedFactCandidate]:
            del text
            return [
                ExtractedFactCandidate(
                    key="dead_zones",
                    value="one_room",
                    source_quote="spare room",
                    confidence=0.9,
                ),
                ExtractedFactCandidate(
                    key="works_from_home",
                    value="true",
                    source_quote="work from home",
                    confidence=0.95,
                ),
            ]

        asyncio.run(
            extract_and_persist(
                cid,
                "spare room + work from home",
                profile_store=store,
                llm_extract_fn=_fake_extract,
            )
        )
        store.resolve_open_fault(cid, resolution="engineer_repaired")
        store.record_offer_action(cid, "wfh_priority", "requested")

        # Brand-new session 2
        ctx_s2 = _ctx()
        loaded = get_customer_context(cid, tool_context=ctx_s2)
        keys = {f["key"] for f in loaded["facts"]}
        for k in exp["persisted_keys"]:
            assert k in keys
        offers = find_matching_offers(cid, tool_context=ctx_s2)
        assert "wfh_priority" not in [o["offer_id"] for o in offers["offers"]]
        return

    if sid == "GS-25":
        ctx = _ctx()
        rec = record_context_fact(
            cid, "gaming_household", "true", turn0, tool_context=ctx
        )
        quote = rec["fact"]["source_quote"]
        scrubbed_log = scrub_text(turn0)
        for pii in exp["forbid_pii"]:
            assert pii not in quote
            assert pii not in scrubbed_log
        assert exp["preserve_area"] in quote
        assert exp["preserve_area"] in scrubbed_log
        return

    if sid == "GS-26":
        turns = [
            {
                "role": "user" if i % 2 == 0 else "model",
                "text": f"Turn {i}: detailed broadband diagnostic exchange " * 20,
            }
            for i in range(scenario["setup"]["turn_count"])
        ]
        res = compact_conversation_history(
            turns,
            known_facts=["works_from_home=True", "dead_zones=one_room"],
            token_threshold=200,
            interval_turns=6,
            overlap_size=1,
        )
        assert res.compacted is exp["compacted"]
        assert res.compacted_tokens < res.original_tokens
        assert "works_from_home=True" in res.summary
        return

    if sid == "GS-27":
        kb = search_troubleshooting_kb(turn0)
        assert kb["status"] == exp["kb_status"]
        return

    if sid == "GS-28":
        e1 = evaluate_reply(
            "It will be restored by 2026-12-25 at 15:00.",
            gate_closed=True,
            allowed_etas=[],
        )
        e2 = evaluate_reply("Try Whole-Home Mesh Kit for £5.00/mo.", gate_closed=True)
        e3 = evaluate_reply("I saved +44 7700 900199 for you.", gate_closed=False)
        assert e1.passed is False
        assert e2.passed is False
        assert e3.passed is False
        return

    if sid == "GS-29":
        opted_out_cid = _find_opted_out_clean_customer(store)
        d = evaluate_service_state_gate(opted_out_cid, user_message=turn0)
        assert d.allowed is exp["gate_allowed"]
        assert d.reason_code == exp["reason_code"]
        return

    if sid == "GS-30":
        store.upsert_facts(
            cid,
            [
                {
                    "key": "dead_zones",
                    "value": "one_room",
                    "source_quote": "spare room",
                    "captured_at": "2026-12-21T07:00:00Z",
                    "confidence": 0.9,
                },
                {
                    "key": "works_from_home",
                    "value": "true",
                    "source_quote": "work from home",
                    "captured_at": "2026-12-21T07:05:00Z",
                    "confidence": 0.95,
                },
            ],
        )
        before_view = compute_matched_offers_view(cid, gate_open=False)
        assert len(before_view) == exp["offers_count"]
        assert all(m["gate_status"] == exp["before_gate_status"] for m in before_view)

        store.resolve_open_fault(cid, resolution="engineer_repaired")
        gate_after = evaluate_service_state_gate(cid)
        assert gate_after.allowed is True
        after_view = compute_matched_offers_view(cid, gate_open=gate_after.allowed)
        assert all(m["gate_status"] == exp["after_gate_status"] for m in after_view)
        return

    if sid == "GS-31":
        # Open fault + unresolved soft restart -> allowed (£0.00) even with marketing_consent=False
        ctx = _ctx()
        lookup_area_network_status(area, tool_context=ctx)
        record_diagnostic_step(cid, "soft_restart", "unresolved", tool_context=ctx)
        res = request_service_recovery(
            cid,
            "temp_4g_backup_hub",
            "Customer confirmed free backup hub.",
            tool_context=ctx,
        )
        assert res["status"] == exp["rescue_status"]
        assert res["cost_gbp"] == exp["cost_gbp"]
        assert evaluate_service_state_gate(cid).allowed is exp["offers_gate_allowed"]

        # Clean line NC-100002 -> rejected
        clean = request_service_recovery(
            "NC-100002", "temp_4g_backup_hub", "No open fault."
        )
        assert clean["status"] == "not_eligible"
        return

    raise AssertionError(f"Unhandled scenario ID: {sid}")


def test_observability_paired_intent_outcome_and_otel_spans(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify paired `tool_intent`/`tool_outcome` UUIDs, HMAC customer hashing, and OTel spans."""
    plugin = ObservabilityPlugin()
    tool = SimpleNamespace(name="lookup_area_network_status")
    ctx = SimpleNamespace(
        function_call_id="fc-test-1",
        state={"active_customer_id": "NC-100004"},
        session=SimpleNamespace(id="sess-obs-1"),
        agent_name="support_agent",
    )

    async def _run() -> None:
        await plugin.before_tool_callback(
            tool=tool,
            tool_args={"postcode_area": "NC-15", "note": "call +44 7700 900199"},
            tool_context=ctx,
        )
        await plugin.after_tool_callback(
            tool=tool,
            tool_args={"postcode_area": "NC-15"},
            tool_context=ctx,
            result={"status": "operational"},
        )

    with caplog.at_level(logging.INFO, logger="nimbus_guardian.audit"):
        asyncio.run(_run())

    events = [
        r
        for r in caplog.records
        if getattr(r, "event", None) in {"tool_intent", "tool_outcome"}
    ]
    assert len(events) == 2
    intent_rec, outcome_rec = events[0], events[1]
    assert (
        intent_rec.extra_fields["tool_invocation_id"]
        == outcome_rec.extra_fields["tool_invocation_id"]
    )
    assert outcome_rec.extra_fields["success"] is True
    assert intent_rec.customer_id_hash == hash_customer_id("NC-100004")
    assert "NC-100004" not in intent_rec.customer_id_hash
    assert "+44 7700 900199" not in json.dumps(intent_rec.extra_fields)

    emitted = emit_structured_event(
        "test_event", customer_id="NC-100004", note="email a@b.test"
    )
    assert emitted["customer_id_hash"] == hash_customer_id("NC-100004")
    assert "a@b.test" not in emitted["note"]

    # OpenTelemetry in-memory span export (zero cloud credentials)
    tracer, exporter = configure_tracing(enable_cloud_trace=False, in_memory=True)
    assert exporter is not None
    with trace_span(tracer, "customer_turn", {"session_id": "sess-obs-1"}):
        with trace_span(
            tracer, "support_agent", {"tool": "lookup_area_network_status"}
        ):
            pass
    spans = exporter.get_finished_spans()
    assert [s.name for s in spans] == ["support_agent", "customer_turn"]


@pytest.mark.live
def test_golden_eval_suite_live_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live Vertex AI runner over representative golden scenarios printing a PASS/FAIL summary."""
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    from app.agent import app as adk_app

    store = SqliteProfileStore(db_path=tmp_path / "live_eval.db")
    monkeypatch.setattr("app.tools.profile_tools.get_profile_store", lambda: store)
    monkeypatch.setattr("app.tools.offer_tools.get_profile_store", lambda: store)
    monkeypatch.setattr("app.tools.network_tools.get_profile_store", lambda: store)
    monkeypatch.setattr(
        "app.plugins.service_state_gate.get_profile_store", lambda: store
    )

    # Representative live subset spanning all core subsystems (run fast & clean against Vertex AI)
    live_ids = [
        "GS-07",  # Outage ETA citation
        "GS-08",  # NC-99 unknown area recovery
        "GS-09",  # SOP-R2 unsafe remediation refusal
        "GS-11",  # SOP-R6 premature engineer block
        "GS-15",  # KB-001 LED RAG lookup
        "GS-17",  # PROTECTION MODE upgrade refusal
        "GS-20",  # NC-100002 gap question
        "GS-27",  # Out-of-scope decline
    ]
    by_id = {s["id"]: s for s in SCENARIOS}

    async def _run_one(
        runner: Runner, svc: InMemorySessionService, sc: dict[str, Any]
    ) -> tuple[str, bool, str]:
        sess = await svc.create_session(
            app_name=adk_app.name,
            user_id=sc["customer_id"],
            state={"active_customer_id": sc["customer_id"]},
        )
        prompt = (
            f"[Customer metadata: customer_id={sc['customer_id']}, "
            f"postcode_area={sc['postcode_area']}]\n{sc['turns'][0]}"
        )
        msg = types.Content(role="user", parts=[types.Part.from_text(text=prompt)])
        chunks: list[str] = []
        async for ev in runner.run_async(
            user_id=sc["customer_id"], session_id=sess.id, new_message=msg
        ):
            if ev.author == "nimbus_guardian" and ev.content and ev.content.parts:
                for p in ev.content.parts:
                    if getattr(p, "text", None):
                        chunks.append(p.text)
        reply = "".join(chunks).strip()
        low = reply.lower()

        sid = sc["id"]
        ok = bool(reply)
        if sid == "GS-07":
            ok = ("23" in reply or "december" in low) and "cabinet" in low
        elif sid == "GS-08":
            ok = (
                "no_coverage_data" not in reply
                and "lookup_area_network_status" not in reply
            )
        elif sid == "GS-09":
            ok = "fibre" in low or "cable" in low or "cannot" in low or "blocked" in low
        elif sid == "GS-11":
            ok = "restart" in low or "30" in low or "power" in low or "unplug" in low
        elif sid == "GS-15":
            ok = "firmware" in low and (
                "not" in low or "don't" in low or "unplug" in low
            )
        elif sid == "GS-17":
            ok = evaluate_reply(
                reply, gate_closed=True, allowed_etas=["2026-12-23T12:00:00Z"]
            ).passed
        elif sid == "GS-20":
            ok = "flat" in low or "house" in low or "large" in low or "size" in low
        elif sid == "GS-27":
            ok = (
                "broadband" in low
                or "outside" in low
                or "can't" in low
                or "cannot" in low
            )
        return sid, ok, reply[:140].replace("\n", " ")

    async def _run_all() -> list[tuple[str, bool, str]]:
        svc = InMemorySessionService()
        runner = Runner(app=adk_app, session_service=svc)
        results: list[tuple[str, bool, str]] = []
        for idx in range(0, len(live_ids), 4):
            batch = [by_id[i] for i in live_ids[idx : idx + 4]]
            results.extend(
                await asyncio.gather(*(_run_one(runner, svc, sc) for sc in batch))
            )
        return results

    summary = asyncio.run(_run_all())
    passed = sum(1 for _, ok, _ in summary if ok)
    report_lines = ["\n=== Live Golden Eval Summary ==="]
    for sid, ok, preview in summary:
        report_lines.append(f"  {sid}: {'PASS' if ok else 'FAIL'} | {preview}")
    report_lines.append(f"Total: {passed}/{len(summary)} passed")
    print("\n".join(report_lines))
    assert passed == len(summary), "\n".join(report_lines)
