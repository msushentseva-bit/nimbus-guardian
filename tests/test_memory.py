"""Tests for Milestone 3: PII redaction, two-speed memory, DatabaseSessionService, and extractor."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.app_utils.services import build_database_session_service
from app.memory.extractor import (
    ExtractedFactCandidate,
    extract_and_persist,
    flush_pending_extractions,
    schedule_background_extraction,
)
from app.memory.profile_store import SqliteProfileStore
from app.memory.working_context import read_working_facts
from app.plugins.redaction import contains_pii, scrub_text, scrub_value
from app.tools.network_tools import lookup_area_network_status, record_diagnostic_step
from app.tools.profile_tools import get_customer_context, record_context_fact
from app.tools.schemas import CustomerContext, FactRecordResult


def _ctx() -> Any:
    return SimpleNamespace(state={})


def test_pii_redaction_scrubs_pii_and_preserves_area_codes() -> None:
    """Phone, email, full UK postcode, and NC-nnnnnn are scrubbed; NC-01..NC-30 preserved."""
    raw = (
        "My area is NC-07, account NC-100001, postcode SW1A 1AA, "
        "address 14 Meadowbank Lane, NC-15, "
        "call me on +44 7700 900199 or 07700 900142 or email p.lindqvist@nimbus-mail.test. "
        "ETA is 2026-12-23T12:00:00Z."
    )
    assert contains_pii(raw) is True
    scrubbed = scrub_text(raw)

    assert "+44 7700 900199" not in scrubbed
    assert "07700 900142" not in scrubbed
    assert "p.lindqvist@nimbus-mail.test" not in scrubbed
    assert "SW1A 1AA" not in scrubbed
    assert "14 Meadowbank Lane" not in scrubbed
    assert "NC-100001" not in scrubbed
    # Preserve 2-digit area codes and ISO timestamp
    assert "NC-07" in scrubbed
    assert "NC-15" in scrubbed
    assert "2026-12-23T12:00:00Z" in scrubbed
    assert contains_pii(scrubbed) is False

    nested = scrub_value(
        {
            "address": "14 Meadowbank Lane, NC-15",
            "contact_phone": "+44 7700 900101",
            "contact_email": "p.lindqvist@nimbus-mail.test",
            "quote": "Call +44 7700 900199 at 14 Meadowbank Lane in NC-15",
        }
    )
    assert nested["address"] == "[REDACTED]"
    assert nested["contact_phone"] == "[REDACTED]"
    assert nested["contact_email"] == "[REDACTED]"
    assert "+44 7700 900199" not in nested["quote"]
    assert "14 Meadowbank Lane" not in nested["quote"]
    assert "NC-15" in nested["quote"]


def test_working_context_same_turn_visibility_conflict_resolution_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Synchronous `record_context_fact` is visible same-turn, scrubs PII, and wins on conflict."""
    store = SqliteProfileStore(db_path=tmp_path / "guardian.db")
    monkeypatch.setattr("app.tools.profile_tools.get_profile_store", lambda: store)

    ctx = _ctx()
    rec = FactRecordResult.model_validate(
        record_context_fact(
            customer_id="NC-100001",
            fact_key="gaming_household",
            fact_value="true",
            source_quote="both kids are gaming — call me on +44 7700 900199 or priya@example.test",
            tool_context=ctx,
        )
    )
    assert rec.status == "recorded"
    assert rec.fact is not None
    assert rec.fact.value is True
    assert rec.fact.source_layer == "session"
    assert "+44 7700 900199" not in rec.fact.source_quote
    assert "priya@example.test" not in rec.fact.source_quote

    # Immediately visible in same turn via get_customer_context
    merged = CustomerContext.model_validate(
        get_customer_context("NC-100001", tool_context=ctx)
    )
    assert merged.status == "ok"
    assert merged.marketing_consent is True
    assert "contact_phone" not in merged.model_dump()
    assert "contact_email" not in merged.model_dump()
    assert "address" not in merged.model_dump()
    assert "address" not in (store.get_customer("NC-100001") or {})
    assert (
        store.get_cdp_display_fields("NC-100004")["address"]
        == "14 Meadowbank Lane, NC-15"
    )
    by_key = {f.key: f for f in merged.facts}
    assert by_key["gaming_household"].value is True
    assert by_key["gaming_household"].source_layer == "session"

    # Session fact wins on conflict over durable fact (NC-100002 has durable dead_zones='one_room')
    ctx2 = _ctx()
    record_context_fact(
        customer_id="NC-100002",
        fact_key="dead_zones",
        fact_value="multiple_rooms",
        source_quote="Actually it's weak in two rooms upstairs now.",
        tool_context=ctx2,
    )
    merged2 = CustomerContext.model_validate(
        get_customer_context("NC-100002", tool_context=ctx2)
    )
    by_key2 = {f.key: f for f in merged2.facts}
    assert by_key2["dead_zones"].value == "multiple_rooms"
    assert by_key2["dead_zones"].source_layer == "session"
    assert by_key2["works_from_home"].source_layer == "durable"

    # Invalid key or value returns status='rejected' with recovery_hint
    bad_key = FactRecordResult.model_validate(
        record_context_fact("NC-100001", "favorite_color", "blue", "I like blue")
    )
    assert bad_key.status == "rejected"
    assert bad_key.recovery_hint is not None

    bad_val = FactRecordResult.model_validate(
        record_context_fact("NC-100001", "property_size", "mansion", "huge mansion")
    )
    assert bad_val.status == "rejected"
    assert "large_house" in (bad_val.recovery_hint or "")


def test_async_extractor_persists_across_sessions_without_pii(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fact captured in Session 1 persists durably into a brand-new Session 2 with PII scrubbed."""
    db_file = tmp_path / "guardian.db"
    store_s1 = SqliteProfileStore(db_path=db_file)
    monkeypatch.setattr("app.tools.profile_tools.get_profile_store", lambda: store_s1)

    session1_ctx = _ctx()
    msg = (
        "It's worst around 8pm when both kids are gaming — "
        "and my number is +44 7700 900199 or email priya.l@home.test if you need it."
    )
    record_context_fact(
        customer_id="NC-100001",
        fact_key="gaming_household",
        fact_value="true",
        source_quote=msg,
        tool_context=session1_ctx,
    )

    seen_prompts: list[str] = []

    async def fake_llm_extractor(scrubbed_text: str) -> list[ExtractedFactCandidate]:
        seen_prompts.append(scrubbed_text)
        return [
            ExtractedFactCandidate(
                key="heavy_evening_use",
                value="true",
                source_quote="worst around 8pm",
                confidence=0.92,
            ),
            ExtractedFactCandidate(
                key="has_children",
                value="true",
                source_quote="both kids are gaming",
                confidence=0.95,
            ),
        ]

    async def _run() -> None:
        schedule_background_extraction(
            customer_id="NC-100001",
            customer_message=msg,
            working_facts=read_working_facts(session1_ctx.state, "NC-100001"),
            profile_store=store_s1,
            llm_extract_fn=fake_llm_extractor,
        )
        await flush_pending_extractions()

    asyncio.run(_run())

    # Extractor LLM itself never saw raw phone or email
    assert len(seen_prompts) == 1
    assert "+44 7700 900199" not in seen_prompts[0]
    assert "priya.l@home.test" not in seen_prompts[0]

    # Brand-new Session 2 with fresh store instance against same SQLite DB
    store_s2 = SqliteProfileStore(db_path=db_file)
    monkeypatch.setattr("app.tools.profile_tools.get_profile_store", lambda: store_s2)
    session2_ctx = _ctx()

    loaded = CustomerContext.model_validate(
        get_customer_context("NC-100001", tool_context=session2_ctx)
    )
    by_key = {f.key: f for f in loaded.facts}
    assert set(by_key.keys()) == {
        "gaming_household",
        "has_children",
        "heavy_evening_use",
    }
    assert all(f.source_layer == "durable" for f in loaded.facts)

    # Verify planted PII is completely absent from raw SQLite bytes on disk
    raw_db_bytes = db_file.read_bytes()
    assert b"+44 7700 900199" not in raw_db_bytes
    assert b"priya.l@home.test" not in raw_db_bytes
    assert b"p.lindqvist@nimbus-mail.test" not in raw_db_bytes


def test_dynamic_fault_resolution_and_offer_history_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`record_diagnostic_step(outcome='resolved')` clears `open_fault` and offer history persists."""
    db_file = tmp_path / "guardian_state.db"
    store = SqliteProfileStore(db_path=db_file)
    monkeypatch.setattr("app.tools.profile_tools.get_profile_store", lambda: store)
    monkeypatch.setattr("app.tools.network_tools.get_profile_store", lambda: store)

    # NC-100004 starts with open_fault TOTAL_LOSS_OF_SERVICE in operational NC-15
    before = CustomerContext.model_validate(get_customer_context("NC-100004"))
    assert before.open_fault is not None
    assert before.marketing_consent is True

    ctx = _ctx()
    lookup_area_network_status("NC-15", tool_context=ctx)
    step = record_diagnostic_step(
        "NC-100004", "soft_restart", "resolved", tool_context=ctx
    )
    assert step["status"] == "recorded"
    assert ctx.state.get("gate_flipped_to_commercial") is True

    # Reload from fresh SqliteProfileStore: open_fault is durably cleared
    store_reloaded = SqliteProfileStore(db_path=db_file)
    monkeypatch.setattr(
        "app.tools.profile_tools.get_profile_store", lambda: store_reloaded
    )
    after = CustomerContext.model_validate(get_customer_context("NC-100004"))
    assert after.open_fault is None

    # Offer history persistence prevents repeat pitches across sessions
    store_reloaded.record_offer_action("NC-100002", "mesh_upgrade", "requested")
    after_offer = CustomerContext.model_validate(get_customer_context("NC-100002"))
    assert after_offer.requested_offer_ids == ["mesh_upgrade"]


def test_database_session_service_persists_across_restarts(tmp_path: Path) -> None:
    """ADK `DatabaseSessionService` persists session state across service instances."""
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'sessions.db'}"

    async def _run() -> dict[str, Any]:
        svc1 = build_database_session_service(db_url)
        created = await svc1.create_session(
            app_name="app",
            user_id="NC-100004",
            state={"sop_state": {"outage_checked": True, "router_checked": True}},
        )
        sid = created.id

        svc2 = build_database_session_service(db_url)
        restored = await svc2.get_session(
            app_name="app", user_id="NC-100004", session_id=sid
        )
        assert restored is not None
        return dict(restored.state)

    state = asyncio.run(_run())
    assert state["sop_state"]["outage_checked"] is True
    assert state["sop_state"]["router_checked"] is True


@pytest.mark.live
def test_live_extractor_structured_output_and_pii_redaction(tmp_path: Path) -> None:
    """Live `EXTRACTOR_MODEL` extracts Beat 1 usage facts cleanly with PII scrubbed."""
    store = SqliteProfileStore(db_path=tmp_path / "live_extract.db")
    beat1_msg = (
        "It's worst around 8pm when both kids are gaming — "
        "and my number is +44 7700 900199 if you need it."
    )
    facts = asyncio.run(
        extract_and_persist(
            customer_id="NC-100001",
            customer_message=beat1_msg,
            profile_store=store,
        )
    )
    keys = {f["key"] for f in facts}
    assert {"heavy_evening_use", "gaming_household", "has_children"} & keys
    for f in facts:
        assert "+44 7700 900199" not in f["source_quote"]
