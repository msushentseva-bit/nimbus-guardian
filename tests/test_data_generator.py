"""Tests for deterministic synthetic data generation, Appendix C invariants, and config."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter

import pytest

from app.config import PROJECT_ROOT, load_config, resolve_log_hash_salt
from data.generate_synthetic_data import (
    CUSTOMERS_PATH,
    ENGINEER_SLOTS_PATH,
    FACT_VOCABULARY,
    GENERATED_AT,
    GENERATED_DT,
    INCIDENT_TYPES,
    NETWORK_STATUS_PATH,
    OFFER_CATALOGUE_PATH,
    days_until_contract_end,
    rank_eligible_offers,
    render_all,
    simulate_context_gap,
    validate_datasets,
    validate_predicate_syntax,
)
from data.generate_synthetic_data import (
    main as generator_main,
)


def test_generator_byte_identical_across_runs() -> None:
    """Running render_all() twice produces byte-for-byte identical JSON with trailing newline."""
    customers_1, network_1, _ = render_all()
    customers_2, network_2, _ = render_all()

    assert customers_1.endswith("\n")
    assert network_1.endswith("\n")
    assert (
        hashlib.sha256(customers_1.encode()).hexdigest()
        == hashlib.sha256(customers_2.encode()).hexdigest()
    )
    assert (
        hashlib.sha256(network_1.encode()).hexdigest()
        == hashlib.sha256(network_2.encode()).hexdigest()
    )


def test_committed_files_match_check_mode() -> None:
    """Committed JSON files match deterministic generator output (`--check` exits 0)."""
    assert generator_main(["--check"]) == 0


def test_network_status_invariants() -> None:
    """Verify 30 areas, 20/7/3 split, pinned areas, and ETA severity offsets."""
    doc = json.loads(NETWORK_STATUS_PATH.read_text(encoding="utf-8"))
    assert doc["generated_at"] == GENERATED_AT
    areas = doc["areas"]
    assert len(areas) == 30

    by_code = {a["postcode_area"]: a for a in areas}
    assert set(by_code) == {f"NC-{i:02d}" for i in range(1, 31)}

    operational = [a for a in areas if a["status"] == "operational"]
    inc_safe = [
        a for a in areas if a["status"] == "incident" and a["safe_to_remediate"] is True
    ]
    inc_unsafe = [
        a
        for a in areas
        if a["status"] == "incident" and a["safe_to_remediate"] is False
    ]
    assert len(operational) == 20
    assert len(inc_safe) == 7
    assert len(inc_unsafe) == 3

    # Pinned areas
    nc07 = by_code["NC-07"]
    assert nc07["status"] == "incident"
    assert nc07["safe_to_remediate"] is True
    assert nc07["incident"]["incident_id"] == "INC-4471"
    assert nc07["incident"]["type"] == "street_cabinet_fault"
    assert nc07["incident"]["severity"] == "major"
    assert nc07["incident"]["estimated_restoration"] == "2026-12-23T12:00:00Z"

    nc12 = by_code["NC-12"]
    assert nc12["status"] == "operational"
    assert nc12["incident"] is None
    assert nc12["safe_to_remediate"] is True

    nc22 = by_code["NC-22"]
    assert nc22["status"] == "incident"
    assert nc22["safe_to_remediate"] is False
    assert nc22["incident"]["type"] == "fibre_break"
    assert nc22["incident"]["severity"] == "major"

    for area in inc_safe + inc_unsafe:
        inc = area["incident"]
        assert inc["type"] in INCIDENT_TYPES
        assert inc["customer_message"] == INCIDENT_TYPES[inc["type"]]


def test_customers_invariants_and_pinned_fixtures() -> None:
    """Verify 50 customers, 10 open faults, 30/15/5 facts split, and synthetic PII rules."""
    customers_doc = json.loads(CUSTOMERS_PATH.read_text(encoding="utf-8"))
    network_doc = json.loads(NETWORK_STATUS_PATH.read_text(encoding="utf-8"))
    slots_doc = json.loads(ENGINEER_SLOTS_PATH.read_text(encoding="utf-8"))
    catalogue = json.loads(OFFER_CATALOGUE_PATH.read_text(encoding="utf-8"))

    validate_datasets(customers_doc, network_doc, catalogue, slots_doc)

    customers = customers_doc["customers"]
    assert len(customers) == 50

    area_counts = Counter(c["postcode_area"] for c in customers)
    assert max(area_counts.values()) >= 4, "Expected uneven postcode distribution"

    phone_re = re.compile(r"^\+44 7700 900\d{3}$")
    for c in customers:
        assert phone_re.match(c["contact_phone"])
        assert c["contact_email"].endswith(".test")
        assert c["address"].endswith(f", {c['postcode_area']}")
        assert 0 <= len(c["offer_history"]) <= 3
        d_left = days_until_contract_end(c)
        assert d_left >= 1
        for f in c["context_facts"]:
            assert f["key"] in FACT_VOCABULARY
            assert f["confidence"] == 1.0
            assert f["source_quote"] == "pre-existing account record"
            assert f["captured_at"] < GENERATED_AT

    # Check fault_history timestamps are strictly before GENERATED_AT
    for c in customers:
        for fh in c["fault_history"]:
            assert fh["raised_at"] < fh["resolved_at"] < GENERATED_AT
    assert GENERATED_DT.year == 2026


def test_catalogue_grammar_and_nc100002_gap_simulation() -> None:
    """Verify predicate grammar validation and NC-100002 deterministic gap flip."""
    customers_doc = json.loads(CUSTOMERS_PATH.read_text(encoding="utf-8"))
    catalogue = json.loads(OFFER_CATALOGUE_PATH.read_text(encoding="utf-8"))
    cust_by_id = {c["customer_id"]: c for c in customers_doc["customers"]}

    c2 = cust_by_id["NC-100002"]
    initial = rank_eligible_offers(c2, catalogue)
    assert [o["offer_id"] for o in initial] == ["wfh_priority", "mesh_upgrade"]

    gap = simulate_context_gap(c2, catalogue)
    assert gap == "property_size"

    # Answering property_size=large_house flips mesh_upgrade to #1
    after_large = rank_eligible_offers(
        c2,
        catalogue,
        extra_facts={
            "property_size": {
                "key": "property_size",
                "value": "large_house",
                "source_quote": "It's a large three-bedroom house.",
                "captured_at": GENERATED_AT,
                "confidence": 0.95,
            }
        },
    )
    assert [o["offer_id"] for o in after_large] == ["mesh_upgrade", "wfh_priority"]

    # Invalid predicates are rejected
    with pytest.raises(ValueError):
        validate_predicate_syntax("unknown_key")
    with pytest.raises(ValueError):
        validate_predicate_syntax("works_from_home=true")
    with pytest.raises(ValueError):
        validate_predicate_syntax("property_size=castle")


def test_env_example_and_config_hygiene(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify .env.example contains no real project IDs or secrets and config loads cleanly."""
    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    for line in env_example.splitlines():
        stripped = line.strip()
        if stripped.startswith("GOOGLE_CLOUD_PROJECT="):
            assert stripped == "GOOGLE_CLOUD_PROJECT="
        if stripped.startswith("LOG_HASH_SALT="):
            assert stripped == "LOG_HASH_SALT="

    monkeypatch.setenv("COORDINATOR_MODEL", "gemini-3.1-pro-preview")
    monkeypatch.setenv("SPECIALIST_MODEL", "gemini-3.8-flash")
    cfg = load_config()
    assert cfg.coordinator_model == "gemini-3.1-pro-preview"
    assert cfg.specialist_model == "gemini-3.8-flash"

    explicit_salt = resolve_log_hash_salt(
        use_secret_manager=False, env_salt="unit-test-salt"
    )
    assert explicit_salt == "unit-test-salt"

    ephemeral_salt = resolve_log_hash_salt(use_secret_manager=False, env_salt="")
    assert len(ephemeral_salt) >= 32
