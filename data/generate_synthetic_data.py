"""Deterministic synthetic data generator and validator for Nimbus Connect Guardian.

Generates:
- ``data/network_status.json`` (30 fictional postcode areas ``NC-01``..``NC-30``)
- ``data/customers.json`` (50 fictional customer accounts, including 4 pinned fixtures
  and Nimbus Hub 4 / Fibre ONT router telemetry)
- ``data/engineer_slots.json`` (AM/PM engineer appointment windows across the next
  5 calendar days relative to ``GENERATED_AT``)

Validates all generated files together with handwritten ``data/offer_catalogue.json``
against Appendix C and Milestone 2b invariants. Uses a fixed PRNG seed and fixed
reference timestamp with zero wall-clock calls so repeated runs are byte-identical.

Usage:
    uv run python data/generate_synthetic_data.py          # write & validate
    uv run python data/generate_synthetic_data.py --check  # validate & check determinism
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import random
import re
import sys
from pathlib import Path
from typing import Any

SEED = 20261221
GENERATED_AT = "2026-12-21T06:00:00Z"
GENERATED_DT = dt.datetime.fromisoformat(GENERATED_AT.replace("Z", "+00:00"))

DATA_DIR = Path(__file__).resolve().parent
CUSTOMERS_PATH = DATA_DIR / "customers.json"
NETWORK_STATUS_PATH = DATA_DIR / "network_status.json"
ENGINEER_SLOTS_PATH = DATA_DIR / "engineer_slots.json"
OFFER_CATALOGUE_PATH = DATA_DIR / "offer_catalogue.json"

ROUTER_MODEL = "Nimbus Hub 4"
WAN_LINK_STATES: frozenset[str] = frozenset({"up", "down", "degraded"})
ONT_LOS_STATES: frozenset[str] = frozenset({"off", "flashing_red", "solid_red"})

FAULT_CODES: tuple[str, ...] = (
    "INTERMITTENT_DROPOUT",
    "SLOW_EVENING_SPEEDS",
    "TOTAL_LOSS_OF_SERVICE",
    "WIFI_DEAD_ZONES",
    "HIGH_LATENCY",
    "LINE_NOISE",
)

INCIDENT_TYPES: dict[str, str] = {
    "street_cabinet_fault": (
        "A fault on the street cabinet serving this area is causing intermittent "
        "dropouts and reduced speeds."
    ),
    "exchange_maintenance": (
        "Planned engineering work at the local exchange is causing brief "
        "interruptions to broadband service."
    ),
    "fibre_break": (
        "A damaged underground fibre cable serving this area has caused a total "
        "loss of broadband service while splice repairs are underway."
    ),
    "power_fault_at_exchange": (
        "A power supply fault at the local exchange is affecting broadband "
        "stability across premises in this area."
    ),
    "congestion_peak_hours": (
        "High evening traffic on the local aggregation link is causing reduced "
        "throughput and elevated latency during peak hours."
    ),
}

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

PLANS: tuple[dict[str, Any], ...] = (
    {
        "plan_id": "broadband_basic",
        "name": "Essential 36Mbps",
        "monthly_cost_gbp": 22.0,
        "tier_rank": 1,
    },
    {
        "plan_id": "fibre_standard",
        "name": "Fibre Standard 67Mbps",
        "monthly_cost_gbp": 28.0,
        "tier_rank": 2,
    },
    {
        "plan_id": "fibre_plus",
        "name": "Fibre Plus 150Mbps",
        "monthly_cost_gbp": 36.0,
        "tier_rank": 3,
    },
    {
        "plan_id": "fibre_ultra",
        "name": "Fibre Ultra 500Mbps",
        "monthly_cost_gbp": 49.0,
        "tier_rank": 4,
    },
)
PLAN_WEIGHTS: tuple[float, ...] = (0.25, 0.40, 0.25, 0.10)
PLAN_BY_ID: dict[str, dict[str, Any]] = {p["plan_id"]: p for p in PLANS}

FIRST_NAMES: tuple[str, ...] = (
    "Alistair",
    "Amara",
    "Beatrix",
    "Callum",
    "Celia",
    "Corin",
    "Daria",
    "Declan",
    "Elodie",
    "Ewan",
    "Freya",
    "Gideon",
    "Harriet",
    "Idris",
    "Imogen",
    "Jasper",
    "Kieran",
    "Linnea",
    "Maren",
    "Mateo",
    "Nadia",
    "Nolan",
    "Orla",
    "Rowan",
    "Sabine",
    "Soren",
    "Talia",
    "Theo",
    "Verity",
    "Zara",
)

LAST_NAMES: tuple[str, ...] = (
    "Alder",
    "Ashford",
    "Bramwell",
    "Calder",
    "Corbett",
    "Dalton",
    "Dunmore",
    "Ellwood",
    "Fairchild",
    "Galloway",
    "Halstead",
    "Hollis",
    "Kerrigan",
    "Langley",
    "Lowry",
    "Mercer",
    "Morland",
    "Norwood",
    "Oakhill",
    "Pemberton",
    "Quinlan",
    "Redfern",
    "Renshaw",
    "Solberg",
    "Stanton",
    "Thorne",
    "Vale",
    "Vance",
    "Whitlock",
    "Winslow",
)

PUBLIC_FIGURE_BLOCKLIST: frozenset[str] = frozenset(
    {
        "Priya Lindqvist",
        "Tomas Brennan",
        "Anneke Ross",
        "David Okafor",
        "Theo Vance",
        "Rowan Atkinson",
        "Declan Donnelly",
        "Freya Allan",
        "Idris Elba",
    }
)

PAST_RESOLUTIONS: tuple[str, ...] = (
    "line_profile_reset",
    "cabinet_port_swap",
    "router_channel_reselection",
    "dropwire_retermination",
    "exchange_card_reseat",
)

FICTIONAL_STREET_NAMES: tuple[str, ...] = (
    "Meadowbank Lane",
    "Willowbrook Way",
    "Ashdown Crescent",
    "Harbourview Rise",
    "Silver Birch Close",
    "Hawthorn Terrace",
    "Millstream Walk",
    "Kestrel Grove",
    "Bramblewood Drive",
    "Coppice Gardens",
    "Larkspur Avenue",
    "Oakhaven Road",
    "Fernhill Mews",
    "Clearwater Court",
    "Sunnyside Place",
    "Thornfield Street",
    "Redwood Way",
    "Windmill Close",
    "Foxglove Rise",
    "Alderbrook Lane",
    "stonebridge Walk",
    "Hazelwood Drive",
    "Riverbend Terrace",
    "Briarwood Crescent",
    "Heatherbank Road",
)

OFFER_CHANNELS: tuple[str, ...] = ("chat", "email", "app")

DECLINE_REASONS_BY_OFFER: dict[str, str] = {
    "evening_boost": "Happy with current evening speeds",
    "wfh_priority": "Employer covers mobile hotspot",
    "mesh_upgrade": "Router repositioned centrally",
    "speed_tier_up": "Current bandwidth sufficient",
    "static_ip": "No inbound hosting needed",
    "family_filter": "Using device-level controls",
    "contract_renewal": "Prefer to wait closer to end date",
    "smart_home_bundle": "No smart-home devices",
}

ACCEPT_REASONS_BY_OFFER: dict[str, str] = {
    "evening_boost": "Added peak-hour priority",
    "wfh_priority": "Added video-call upstream priority",
    "mesh_upgrade": "Added mesh kit for upstairs coverage",
    "speed_tier_up": "Upgraded speed tier",
    "static_ip": "Added static IPv4 address",
    "family_filter": "Enabled free parental controls",
    "contract_renewal": "Renewed on current tier",
    "smart_home_bundle": "Added smart-home Wi-Fi priority",
}

PHONE_RE = re.compile(r"^\+44 7700 900\d{3}$")
ADDRESS_RE = re.compile(r"^\d{1,3} [A-Za-z ]+, NC-\d{2}$")


def _iso_utc(value: dt.datetime) -> str:
    return value.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: str) -> dt.datetime:
    return dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))


def generate_network_status(rng: random.Random) -> dict[str, Any]:
    """Generate the 30 fictional postcode areas (``NC-01``..``NC-30``)."""
    all_codes = [f"NC-{i:02d}" for i in range(1, 31)]
    # Pin NC-07 (incident, safe), NC-12 & NC-15 (operational, safe), NC-22 (incident, unsafe)
    pinned_codes = {"NC-07", "NC-12", "NC-15", "NC-22"}
    remaining = [code for code in all_codes if code not in pinned_codes]

    # Need overall: 20 operational, 7 incident (safe=True), 3 incident (safe=False).
    # Pinned already provide: NC-12 & NC-15 (2 operational), NC-07 (1 incident_safe),
    # NC-22 (1 incident_unsafe).
    # Remaining 26 split into: 18 operational, 6 incident_safe, 2 incident_unsafe.
    shuffled = remaining[:]
    rng.shuffle(shuffled)
    incident_safe_codes = set(shuffled[:6])
    incident_unsafe_codes = set(shuffled[6:8])

    safe_specs = [
        ("congestion_peak_hours", "minor", 4, 88),
        ("exchange_maintenance", "minor", 5, 64),
        ("street_cabinet_fault", "moderate", 14, 115),
        ("power_fault_at_exchange", "moderate", 18, 210),
        ("congestion_peak_hours", "moderate", 12, 95),
        ("street_cabinet_fault", "major", 52, 168),
    ]
    unsafe_specs = [
        ("fibre_break", "major", 56, 310),
        ("power_fault_at_exchange", "moderate", 20, 245),
    ]

    safe_idx = 0
    unsafe_idx = 0
    inc_seq = 4472

    areas: list[dict[str, Any]] = []
    for code in all_codes:
        if code == "NC-07":
            areas.append(
                {
                    "postcode_area": "NC-07",
                    "status": "incident",
                    "incident": {
                        "incident_id": "INC-4471",
                        "type": "street_cabinet_fault",
                        "severity": "major",
                        "started_at": "2026-12-20T14:30:00Z",
                        "estimated_restoration": "2026-12-23T12:00:00Z",
                        "premises_affected": 142,
                        "customer_message": INCIDENT_TYPES["street_cabinet_fault"],
                    },
                    "safe_to_remediate": True,
                    "last_updated": GENERATED_AT,
                }
            )
        elif code in {"NC-12", "NC-15"}:
            areas.append(
                {
                    "postcode_area": code,
                    "status": "operational",
                    "incident": None,
                    "safe_to_remediate": True,
                    "last_updated": GENERATED_AT,
                }
            )
        elif code == "NC-22":
            areas.append(
                {
                    "postcode_area": "NC-22",
                    "status": "incident",
                    "incident": {
                        "incident_id": "INC-4489",
                        "type": "fibre_break",
                        "severity": "major",
                        "started_at": "2026-12-20T22:15:00Z",
                        "estimated_restoration": "2026-12-23T18:00:00Z",
                        "premises_affected": 276,
                        "customer_message": INCIDENT_TYPES["fibre_break"],
                    },
                    "safe_to_remediate": False,
                    "last_updated": GENERATED_AT,
                }
            )
        elif code in incident_safe_codes:
            inc_type, severity, eta_hours, premises = safe_specs[safe_idx]
            safe_idx += 1
            started_offset_h = rng.randint(2, 16)
            areas.append(
                {
                    "postcode_area": code,
                    "status": "incident",
                    "incident": {
                        "incident_id": f"INC-{inc_seq}",
                        "type": inc_type,
                        "severity": severity,
                        "started_at": _iso_utc(
                            GENERATED_DT - dt.timedelta(hours=started_offset_h)
                        ),
                        "estimated_restoration": _iso_utc(
                            GENERATED_DT + dt.timedelta(hours=eta_hours)
                        ),
                        "premises_affected": premises,
                        "customer_message": INCIDENT_TYPES[inc_type],
                    },
                    "safe_to_remediate": True,
                    "last_updated": GENERATED_AT,
                }
            )
            inc_seq += 1
        elif code in incident_unsafe_codes:
            inc_type, severity, eta_hours, premises = unsafe_specs[unsafe_idx]
            unsafe_idx += 1
            started_offset_h = rng.randint(3, 18)
            areas.append(
                {
                    "postcode_area": code,
                    "status": "incident",
                    "incident": {
                        "incident_id": f"INC-{inc_seq}",
                        "type": inc_type,
                        "severity": severity,
                        "started_at": _iso_utc(
                            GENERATED_DT - dt.timedelta(hours=started_offset_h)
                        ),
                        "estimated_restoration": _iso_utc(
                            GENERATED_DT + dt.timedelta(hours=eta_hours)
                        ),
                        "premises_affected": premises,
                        "customer_message": INCIDENT_TYPES[inc_type],
                    },
                    "safe_to_remediate": False,
                    "last_updated": GENERATED_AT,
                }
            )
            inc_seq += 1
        else:
            areas.append(
                {
                    "postcode_area": code,
                    "status": "operational",
                    "incident": None,
                    "safe_to_remediate": True,
                    "last_updated": GENERATED_AT,
                }
            )

    return {"generated_at": GENERATED_AT, "areas": areas}


def _make_preseeded_fact(key: str, value: Any, days_ago: int) -> dict[str, Any]:
    captured_dt = GENERATED_DT - dt.timedelta(days=days_ago, hours=4)
    return {
        "key": key,
        "value": value,
        "source_quote": "pre-existing account record",
        "captured_at": _iso_utc(captured_dt),
        "confidence": 1.0,
    }


def _has_contradictory_facts(facts: dict[str, Any]) -> bool:
    if (
        facts.get("property_size") == "flat"
        and facts.get("dead_zones") == "multiple_rooms"
    ):
        return True
    return bool(
        facts.get("multiple_users") is False and facts.get("has_children") is True
    )


def _build_rich_fact_sets() -> list[list[dict[str, Any]]]:
    """Five rich (4+ facts) pre-seeded profiles with zero contradictions."""
    templates: list[list[tuple[str, Any, int]]] = [
        [
            ("heavy_evening_use", True, 45),
            ("gaming_household", True, 30),
            ("multiple_users", True, 30),
            ("streaming_heavy", True, 25),
            ("property_size", "small_house", 60),
        ],
        [
            ("works_from_home", True, 50),
            ("runs_business", True, 40),
            ("smart_home", True, 20),
            ("property_size", "large_house", 55),
            ("dead_zones", "none", 55),
        ],
        [
            ("multiple_users", True, 35),
            ("has_children", True, 35),
            ("streaming_heavy", True, 18),
            ("dead_zones", "multiple_rooms", 14),
            ("property_size", "large_house", 40),
        ],
        [
            ("smart_home", True, 28),
            ("multiple_users", True, 28),
            ("works_from_home", True, 22),
            ("heavy_evening_use", False, 22),
        ],
        [
            ("has_children", True, 65),
            ("multiple_users", True, 65),
            ("gaming_household", True, 19),
            ("heavy_evening_use", True, 19),
            ("dead_zones", "one_room", 12),
        ],
    ]
    return [
        [_make_preseeded_fact(k, v, days_ago) for k, v, days_ago in group]
        for group in templates
    ]


def _build_partial_fact_sets(rng: random.Random) -> list[list[dict[str, Any]]]:
    """Fourteen partial (1-3 facts) pre-seeded profiles ensuring full offer coverage."""
    curated: list[list[tuple[str, Any, int]]] = [
        [("has_children", True, 40)],
        [("runs_business", True, 32), ("smart_home", True, 30)],
        [("smart_home", True, 25)],
        [("heavy_evening_use", True, 21), ("gaming_household", True, 21)],
        [("multiple_users", True, 50), ("streaming_heavy", True, 48)],
        [("works_from_home", True, 15), ("property_size", "flat", 15)],
        [("dead_zones", "one_room", 27), ("property_size", "large_house", 27)],
        [("has_children", True, 33), ("multiple_users", True, 33)],
    ]
    result = [
        [_make_preseeded_fact(k, v, days_ago) for k, v, days_ago in group]
        for group in curated
    ]

    all_keys = list(FACT_VOCABULARY.keys())
    while len(result) < 14:
        count = rng.randint(1, 3)
        chosen_keys = rng.sample(all_keys, count)
        candidate: dict[str, Any] = {}
        for k in chosen_keys:
            candidate[k] = rng.choice(FACT_VOCABULARY[k])
        if _has_contradictory_facts(candidate):
            continue
        result.append(
            [
                _make_preseeded_fact(k, v, rng.randint(10, 90))
                for k, v in candidate.items()
            ]
        )
    return result


def _generate_unique_names(rng: random.Random, count: int) -> list[str]:
    names: list[str] = []
    seen = set(PUBLIC_FIGURE_BLOCKLIST)
    pool = [f"{fn} {ln}" for fn in FIRST_NAMES for ln in LAST_NAMES]
    rng.shuffle(pool)
    for full_name in pool:
        if full_name not in seen:
            seen.add(full_name)
            names.append(full_name)
            if len(names) == count:
                return names
    raise RuntimeError("Insufficient unique name combinations.")


def _make_email(display_name: str, seq: int) -> str:
    first, last = display_name.lower().split(" ", 1)
    clean_last = re.sub(r"[^a-z]", "", last)
    return f"{first[0]}.{clean_last}{seq}@nimbus-mail.test"


def _build_seeded_router(
    rng: random.Random,
    *,
    open_fault: dict[str, Any] | None,
    force_firmware_updating: bool = False,
) -> dict[str, Any]:
    """Generate realistic Nimbus Hub 4 + Fibre ONT telemetry aligned with fault state."""
    if force_firmware_updating:
        reboot_dt = GENERATED_DT - dt.timedelta(minutes=6)
        return {
            "model": ROUTER_MODEL,
            "online": False,
            "wan_link": "down",
            "led_state": "power_flashing_white",
            "ont_los_led": "off",
            "uptime_hours": 0,
            "firmware_updating": True,
            "last_reboot_at": _iso_utc(reboot_dt),
        }

    if open_fault is not None:
        fcode = open_fault["fault_code"]
        if fcode == "TOTAL_LOSS_OF_SERVICE":
            reboot_h = rng.randint(1, 12)
            return {
                "model": ROUTER_MODEL,
                "online": False,
                "wan_link": "down",
                "led_state": "broadband_solid_red",
                "ont_los_led": "solid_red",
                "uptime_hours": 0,
                "firmware_updating": False,
                "last_reboot_at": _iso_utc(GENERATED_DT - dt.timedelta(hours=reboot_h)),
            }
        if fcode in {"INTERMITTENT_DROPOUT", "LINE_NOISE"}:
            uptime_h = rng.randint(1, 18)
            return {
                "model": ROUTER_MODEL,
                "online": True,
                "wan_link": "degraded",
                "led_state": "broadband_flashing_amber",
                "ont_los_led": "flashing_red" if fcode == "LINE_NOISE" else "off",
                "uptime_hours": uptime_h,
                "firmware_updating": False,
                "last_reboot_at": _iso_utc(GENERATED_DT - dt.timedelta(hours=uptime_h)),
            }
        if fcode in {"SLOW_EVENING_SPEEDS", "HIGH_LATENCY"}:
            uptime_h = rng.randint(48, 480)
            return {
                "model": ROUTER_MODEL,
                "online": True,
                "wan_link": "degraded",
                "led_state": "broadband_solid_green",
                "ont_los_led": "off",
                "uptime_hours": uptime_h,
                "firmware_updating": False,
                "last_reboot_at": _iso_utc(GENERATED_DT - dt.timedelta(hours=uptime_h)),
            }

    # Clean line or WIFI_DEAD_ZONES (WAN link is healthy)
    uptime_h = rng.randint(72, 920)
    return {
        "model": ROUTER_MODEL,
        "online": True,
        "wan_link": "up",
        "led_state": "broadband_solid_green",
        "ont_los_led": "off",
        "uptime_hours": uptime_h,
        "firmware_updating": False,
        "last_reboot_at": _iso_utc(GENERATED_DT - dt.timedelta(hours=uptime_h)),
    }


def generate_customers(
    rng: random.Random,
    network_status: dict[str, Any],
    catalogue: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Generate 50 fictional customer records (4 pinned + 46 seeded)."""
    offer_cat = (
        catalogue
        if catalogue is not None
        else json.loads(OFFER_CATALOGUE_PATH.read_text(encoding="utf-8"))
    )
    offer_by_id = {o["offer_id"]: o for o in offer_cat}

    pinned_customers: list[dict[str, Any]] = [
        {
            "customer_id": "NC-100001",
            "display_name": "Priya Lindqvist",
            "address": "28 Willowbrook Way, NC-07",
            "postcode_area": "NC-07",
            "plan": dict(PLAN_BY_ID["fibre_standard"]),
            "contract_end_date": "2027-08-31",
            "customer_since": "2023-05-12",
            "open_fault": {
                "fault_code": "SLOW_EVENING_SPEEDS",
                "raised_at": "2026-12-20T20:15:00Z",
                "status": "open",
            },
            "fault_history": [
                {
                    "fault_code": "INTERMITTENT_DROPOUT",
                    "raised_at": "2026-06-14T09:15:00Z",
                    "resolved_at": "2026-06-15T16:40:00Z",
                    "resolution": "line_profile_reset",
                }
            ],
            "offer_history": [
                {
                    "offer_id": "static_ip",
                    "offer_name": offer_by_id["static_ip"]["name"],
                    "monthly_cost_gbp": float(
                        offer_by_id["static_ip"]["monthly_cost_gbp"]
                    ),
                    "offered_at": "2026-05-18T11:20:00Z",
                    "channel": "email",
                    "status": "declined",
                    "reason": "No inbound hosting needed",
                }
            ],
            "context_facts": [],
            "router": {
                "model": ROUTER_MODEL,
                "online": True,
                "wan_link": "degraded",
                "led_state": "broadband_flashing_amber",
                "ont_los_led": "off",
                "uptime_hours": 184,
                "firmware_updating": False,
                "last_reboot_at": "2026-12-13T14:00:00Z",
            },
            "marketing_consent": True,
            "contact_phone": "+44 7700 900101",
            "contact_email": "p.lindqvist@nimbus-mail.test",
        },
        {
            "customer_id": "NC-100002",
            "display_name": "Tomas Brennan",
            "address": "7 Ashdown Crescent, NC-12",
            "postcode_area": "NC-12",
            "plan": dict(PLAN_BY_ID["fibre_standard"]),
            "contract_end_date": "2027-09-30",
            "customer_since": "2022-11-03",
            "open_fault": None,
            "fault_history": [],
            "offer_history": [],
            "context_facts": [
                {
                    "key": "dead_zones",
                    "value": "one_room",
                    "source_quote": "pre-existing account record",
                    "captured_at": "2026-11-10T10:00:00Z",
                    "confidence": 1.0,
                },
                {
                    "key": "works_from_home",
                    "value": True,
                    "source_quote": "pre-existing account record",
                    "captured_at": "2026-11-15T10:00:00Z",
                    "confidence": 1.0,
                },
                {
                    "key": "runs_business",
                    "value": False,
                    "source_quote": "pre-existing account record",
                    "captured_at": "2026-11-15T10:00:00Z",
                    "confidence": 1.0,
                },
            ],
            "router": {
                "model": ROUTER_MODEL,
                "online": True,
                "wan_link": "up",
                "led_state": "broadband_solid_green",
                "ont_los_led": "off",
                "uptime_hours": 412,
                "firmware_updating": False,
                "last_reboot_at": "2026-12-04T02:00:00Z",
            },
            "marketing_consent": True,
            "contact_phone": "+44 7700 900102",
            "contact_email": "t.brennan@nimbus-mail.test",
        },
        {
            "customer_id": "NC-100003",
            "display_name": "Anneke Ross",
            "address": "41 Harbourview Rise, NC-22",
            "postcode_area": "NC-22",
            "plan": dict(PLAN_BY_ID["fibre_standard"]),
            "contract_end_date": "2027-10-31",
            "customer_since": "2024-02-19",
            "open_fault": {
                "fault_code": "TOTAL_LOSS_OF_SERVICE",
                "raised_at": "2026-12-21T01:10:00Z",
                "status": "open",
            },
            "fault_history": [],
            "offer_history": [],
            "context_facts": [],
            "router": {
                "model": ROUTER_MODEL,
                "online": False,
                "wan_link": "down",
                "led_state": "broadband_solid_red",
                "ont_los_led": "solid_red",
                "uptime_hours": 0,
                "firmware_updating": False,
                "last_reboot_at": "2026-12-21T01:15:00Z",
            },
            "marketing_consent": True,
            "contact_phone": "+44 7700 900103",
            "contact_email": "a.ross@nimbus-mail.test",
        },
        {
            "customer_id": "NC-100004",
            "display_name": "David Okafor",
            "address": "14 Meadowbank Lane, NC-15",
            "postcode_area": "NC-15",
            "plan": dict(PLAN_BY_ID["fibre_standard"]),
            "contract_end_date": "2027-11-30",
            "customer_since": "2023-09-08",
            "open_fault": {
                "fault_code": "TOTAL_LOSS_OF_SERVICE",
                "raised_at": "2026-12-21T03:45:00Z",
                "status": "open",
            },
            "fault_history": [],
            "offer_history": [
                {
                    "offer_id": "contract_renewal",
                    "offer_name": offer_by_id["contract_renewal"]["name"],
                    "monthly_cost_gbp": float(
                        offer_by_id["contract_renewal"]["monthly_cost_gbp"]
                    ),
                    "offered_at": "2025-11-30T11:00:00Z",
                    "channel": "email",
                    "status": "accepted",
                    "reason": "Renewed on current tier",
                },
                {
                    "offer_id": "smart_home_bundle",
                    "offer_name": offer_by_id["smart_home_bundle"]["name"],
                    "monthly_cost_gbp": float(
                        offer_by_id["smart_home_bundle"]["monthly_cost_gbp"]
                    ),
                    "offered_at": "2026-11-01T15:30:00Z",
                    "channel": "app",
                    "status": "declined",
                    "reason": "No smart-home devices",
                },
            ],
            "context_facts": [],
            "router": {
                "model": ROUTER_MODEL,
                "online": False,
                "wan_link": "down",
                "led_state": "broadband_solid_red",
                "ont_los_led": "flashing_red",
                "uptime_hours": 0,
                "firmware_updating": False,
                "last_reboot_at": "2026-12-21T03:50:00Z",
            },
            "marketing_consent": True,
            "contact_phone": "+44 7700 900104",
            "contact_email": "d.okafor@nimbus-mail.test",
        },
    ]

    incident_areas = [
        a["postcode_area"] for a in network_status["areas"] if a["status"] == "incident"
    ]
    all_areas = [a["postcode_area"] for a in network_status["areas"]]

    hub_areas = {"NC-03", "NC-07", "NC-12", "NC-19"}
    area_weights = [5.0 if code in hub_areas else 1.2 for code in all_areas]

    names = _generate_unique_names(rng, 46)
    rich_sets = _build_rich_fact_sets()
    partial_sets = _build_partial_fact_sets(rng)

    # 46 generated customers (NC-100005..NC-100050):
    # - Indices 0..4 (5 customers): rich facts (4+), clean line
    # - Indices 5..18 (14 customers): partial facts (1-3), clean line (14 + NC-100002 = 15)
    # - Indices 19..25 (7 customers): open_fault (7 + 3 pinned = 10 open faults), empty facts
    # - Indices 26..45 (20 customers): empty facts, clean line (20 + 7 + 3 pinned = 30 empty)
    # Index 45 (`NC-100050`) has `firmware_updating=True` in a clean area for SOP-R4 testing.
    customers: list[dict[str, Any]] = list(pinned_customers)

    for idx in range(46):
        seq_num = idx + 5  # 5..50 -> NC-100005..NC-100050
        customer_id = f"NC-{100000 + seq_num}"
        display_name = names[idx]

        has_open_fault = 19 <= idx <= 25
        if has_open_fault and idx < 23:
            postcode_area = rng.choice(incident_areas)
        elif idx == 45:
            postcode_area = "NC-12"
        else:
            postcode_area = rng.choices(all_areas, weights=area_weights, k=1)[0]

        if idx in {0, 2, 4, 8, 9}:
            plan = dict(PLAN_BY_ID["fibre_standard"])
        else:
            plan = dict(rng.choices(PLANS, weights=PLAN_WEIGHTS, k=1)[0])

        if 26 <= idx <= 32 or idx == 20:
            days_out = rng.randint(31, 85)
        else:
            days_out = rng.randint(95, 660)
        contract_end_date = (
            GENERATED_DT.date() + dt.timedelta(days=days_out)
        ).isoformat()

        since_days_ago = rng.randint(240, 1400)
        customer_since = (
            GENERATED_DT.date() - dt.timedelta(days=since_days_ago)
        ).isoformat()

        if has_open_fault:
            fault_code = FAULT_CODES[(idx - 19) % len(FAULT_CODES)]
            raised_h = rng.randint(2, 36)
            open_fault: dict[str, Any] | None = {
                "fault_code": fault_code,
                "raised_at": _iso_utc(GENERATED_DT - dt.timedelta(hours=raised_h)),
                "status": "open",
            }
        else:
            open_fault = None

        history_count = rng.choices(
            [0, 1, 2, 3], weights=[0.45, 0.30, 0.15, 0.10], k=1
        )[0]
        fault_history: list[dict[str, Any]] = []
        for _ in range(history_count):
            days_back = rng.randint(15, 350)
            duration_hours = rng.randint(3, 60)
            raised_dt = GENERATED_DT - dt.timedelta(
                days=days_back, hours=duration_hours
            )
            resolved_dt = raised_dt + dt.timedelta(hours=duration_hours)
            fault_history.append(
                {
                    "fault_code": rng.choice(FAULT_CODES),
                    "raised_at": _iso_utc(raised_dt),
                    "resolved_at": _iso_utc(resolved_dt),
                    "resolution": rng.choice(PAST_RESOLUTIONS),
                }
            )
        fault_history.sort(key=lambda item: item["raised_at"])

        if idx < 5:
            context_facts = rich_sets[idx]
        elif idx < 19:
            context_facts = partial_sets[idx - 5]
        else:
            context_facts = []

        router = _build_seeded_router(
            rng, open_fault=open_fault, force_firmware_updating=(idx == 45)
        )
        # ~80% of generated customers opt in to marketing_consent (ensure several opt out)
        marketing_consent = rng.random() < 0.80

        phone_suffix = 100 + seq_num  # 105..150 (never collides with 199)
        contact_phone = f"+44 7700 900{phone_suffix:03d}"
        contact_email = _make_email(display_name, seq_num)

        # Separate deterministic stream for CDP address & CVM offer_history so
        # primary rng sequence (plans, areas, faults, consent, slots) stays unchanged.
        extra_rng = random.Random(SEED + 1000 + seq_num)
        street_raw = FICTIONAL_STREET_NAMES[idx % len(FICTIONAL_STREET_NAMES)]
        street_title = street_raw[0].upper() + street_raw[1:]
        house_no = extra_rng.randint(2, 118)
        address = f"{house_no} {street_title}, {postcode_area}"

        # 0-3 historical offer entries; for rich/partial clean profiles, keep current
        # top offers unblocked (older >90d declines only) so all 8 offers stay covered.
        hist_n = extra_rng.choices([0, 1, 2, 3], weights=[0.40, 0.30, 0.20, 0.10], k=1)[
            0
        ]
        if idx < 19:
            # Keep rich/partial demo profiles unblocked by active/recent-decline history
            hist_n = 1 if idx % 3 == 0 else 0

        offer_history: list[dict[str, Any]] = []
        chosen_offer_ids = extra_rng.sample(sorted(offer_by_id.keys()), hist_n)
        for oid in chosen_offer_ids:
            ometa = offer_by_id[oid]
            if idx < 19:
                # Declined >90 days ago so eligibility coverage is preserved
                days_ago = extra_rng.randint(110, 260)
                status = "declined"
            else:
                days_ago = extra_rng.randint(15, 280)
                status = "accepted" if extra_rng.random() < 0.35 else "declined"
                # Avoid blocking contract_renewal on customers within 90d renewal window
                if oid == "contract_renewal" and days_out <= 90:
                    days_ago = extra_rng.randint(120, 300)
                    status = "declined"
            offered_dt = GENERATED_DT - dt.timedelta(
                days=days_ago, hours=extra_rng.randint(1, 18)
            )
            reason = (
                ACCEPT_REASONS_BY_OFFER[oid]
                if status == "accepted"
                else DECLINE_REASONS_BY_OFFER[oid]
            )
            offer_history.append(
                {
                    "offer_id": oid,
                    "offer_name": ometa["name"],
                    "monthly_cost_gbp": float(ometa["monthly_cost_gbp"]),
                    "offered_at": _iso_utc(offered_dt),
                    "channel": extra_rng.choice(OFFER_CHANNELS),
                    "status": status,
                    "reason": reason,
                }
            )
        offer_history.sort(key=lambda item: item["offered_at"])

        customers.append(
            {
                "customer_id": customer_id,
                "display_name": display_name,
                "address": address,
                "postcode_area": postcode_area,
                "plan": plan,
                "contract_end_date": contract_end_date,
                "customer_since": customer_since,
                "open_fault": open_fault,
                "fault_history": fault_history,
                "offer_history": offer_history,
                "context_facts": context_facts,
                "router": router,
                "marketing_consent": marketing_consent,
                "contact_phone": contact_phone,
                "contact_email": contact_email,
            }
        )

    return {"generated_at": GENERATED_AT, "customers": customers}


def generate_engineer_slots(rng: random.Random) -> dict[str, Any]:
    """Generate deterministic AM/PM engineer slots across the next 5 days per area."""
    base_date = GENERATED_DT.date()
    all_codes = [f"NC-{i:02d}" for i in range(1, 31)]
    windows = (
        ("AM", "08:00", "13:00"),
        ("PM", "13:00", "18:00"),
    )

    slots: list[dict[str, Any]] = []
    for code in all_codes:
        compact_area = code.replace("-", "")
        area_slots: list[dict[str, Any]] = []
        for day_offset in range(1, 6):
            slot_date = base_date + dt.timedelta(days=day_offset)
            date_iso = slot_date.isoformat()
            date_compact = slot_date.strftime("%Y%m%d")
            for win_code, start_t, end_t in windows:
                available = rng.random() < 0.75
                if code == "NC-15" and day_offset in {1, 2}:
                    available = True
                area_slots.append(
                    {
                        "slot_id": f"SLOT-{compact_area}-{date_compact}-{win_code}",
                        "postcode_area": code,
                        "date": date_iso,
                        "window": win_code,
                        "start_time": start_t,
                        "end_time": end_t,
                        "available": available,
                    }
                )
        # Guarantee every area has at least 4 available windows
        if sum(1 for s in area_slots if s["available"]) < 4:
            for s in area_slots[:4]:
                s["available"] = True
        slots.extend(area_slots)

    return {"generated_at": GENERATED_AT, "slots": slots}


# ---------------------------------------------------------------------------
# Predicate Grammar & Offer Ranking / Gap Simulation (Appendix C §3, §6, §8)
# ---------------------------------------------------------------------------


def validate_predicate_syntax(predicate: str) -> None:
    """Raise ``ValueError`` if ``predicate`` violates the Appendix C §3 grammar."""
    if "=" in predicate:
        key, val = predicate.split("=", 1)
        if key not in FACT_VOCABULARY:
            raise ValueError(f"Unknown key in equality predicate: {predicate!r}")
        allowed = FACT_VOCABULARY[key]
        if isinstance(allowed[0], bool):
            raise ValueError(
                f"Boolean key {key!r} must not use '=value' syntax in {predicate!r}"
            )
        if val not in allowed:
            raise ValueError(
                f"Invalid enum value {val!r} for key {key!r} in {predicate!r}"
            )
        return

    if predicate in DERIVED_FLAGS:
        return
    if predicate in FACT_VOCABULARY:
        return
    raise ValueError(f"Unknown predicate token: {predicate!r}")


def evaluate_predicate(
    predicate: str,
    facts_by_key: dict[str, dict[str, Any]],
    derived_flags: dict[str, bool],
) -> bool:
    """Evaluate a single catalogue predicate against customer facts and derived flags."""
    validate_predicate_syntax(predicate)
    if "=" in predicate:
        key, expected = predicate.split("=", 1)
        fact = facts_by_key.get(key)
        return fact is not None and fact["value"] == expected

    if predicate in DERIVED_FLAGS:
        return bool(derived_flags.get(predicate, False))

    fact = facts_by_key.get(predicate)
    if fact is None:
        return False
    allowed = FACT_VOCABULARY[predicate]
    if isinstance(allowed[0], bool):
        return fact["value"] is True
    return fact["value"] in allowed


def compute_derived_flags(customer: dict[str, Any]) -> dict[str, bool]:
    return {"already_on_top_tier": customer["plan"]["tier_rank"] == 4}


def days_until_contract_end(
    customer: dict[str, Any], reference_iso: str = GENERATED_AT
) -> int:
    ref_date = _parse_iso_utc(reference_iso).date()
    end_date = dt.date.fromisoformat(customer["contract_end_date"])
    return (end_date - ref_date).days


def rank_eligible_offers(
    customer: dict[str, Any],
    catalogue: list[dict[str, Any]],
    *,
    extra_facts: dict[str, dict[str, Any]] | None = None,
    current_turn_fault_code: str | None = None,
    reference_iso: str = GENERATED_AT,
) -> list[dict[str, Any]]:
    """Return eligible offers ranked deterministically per Section 5.3."""
    facts_by_key: dict[str, dict[str, Any]] = {
        f["key"]: f for f in customer.get("context_facts", [])
    }
    if extra_facts:
        facts_by_key.update(extra_facts)

    derived = compute_derived_flags(customer)
    days_left = days_until_contract_end(customer, reference_iso)

    problem_offer_map = {
        "WIFI_DEAD_ZONES": "mesh_upgrade",
        "SLOW_EVENING_SPEEDS": "evening_boost",
    }
    problem_target = problem_offer_map.get(current_turn_fault_code or "")

    eligible: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    for offer in catalogue:
        if any(
            evaluate_predicate(excl, facts_by_key, derived)
            for excl in offer.get("excluded_if", [])
        ):
            continue

        max_days = offer.get("requires_contract_ending_within_days")
        if max_days is not None and not (0 <= days_left <= int(max_days)):
            continue

        if not all(
            evaluate_predicate(req, facts_by_key, derived)
            for req in offer.get("requires_facts", [])
        ):
            continue

        matched_timestamps: list[str] = []
        for req in offer.get("requires_facts", []):
            base_key = req.split("=", 1)[0]
            if base_key in facts_by_key:
                matched_timestamps.append(facts_by_key[base_key]["captured_at"])

        boost_count = 0
        for boost in offer.get("boosted_by_facts", []):
            if evaluate_predicate(boost, facts_by_key, derived):
                boost_count += 1
                base_key = boost.split("=", 1)[0]
                if base_key in facts_by_key:
                    matched_timestamps.append(facts_by_key[base_key]["captured_at"])

        latest_ts = max(matched_timestamps) if matched_timestamps else ""
        solves_current = 1 if offer["offer_id"] == problem_target else 0
        is_zero_cost = 1 if float(offer["monthly_cost_gbp"]) == 0.0 else 0

        latest_epoch = (
            _parse_iso_utc(latest_ts).timestamp() if latest_ts else float("-inf")
        )
        sort_key = (
            -solves_current,
            -boost_count,
            -latest_epoch,
            -is_zero_cost,
            offer["offer_id"],
        )
        eligible.append((sort_key, offer))

    eligible.sort(key=lambda pair: pair[0])
    return [offer for _, offer in eligible]


def simulate_context_gap(
    customer: dict[str, Any],
    catalogue: list[dict[str, Any]],
    *,
    reference_iso: str = GENERATED_AT,
) -> str | None:
    """Return the single highest-value unknown ``fact_key`` if knowing it flips #1."""
    known_keys = {f["key"] for f in customer.get("context_facts", [])}
    baseline = rank_eligible_offers(customer, catalogue, reference_iso=reference_iso)
    baseline_top = baseline[0]["offer_id"] if baseline else None

    if len(baseline) >= 2:
        allowed_offer_ids = {o["offer_id"] for o in baseline}
        scoped_catalogue = [o for o in catalogue if o["offer_id"] in allowed_offer_ids]
    else:
        scoped_catalogue = catalogue

    best_key: str | None = None
    best_flips = 0

    for key, allowed_values in FACT_VOCABULARY.items():
        if key in known_keys:
            continue
        flips = 0
        for val in allowed_values:
            sim_fact = {
                key: {
                    "key": key,
                    "value": val,
                    "source_quote": "simulated",
                    "captured_at": reference_iso,
                    "confidence": 1.0,
                }
            }
            ranked = rank_eligible_offers(
                customer,
                scoped_catalogue,
                extra_facts=sim_fact,
                reference_iso=reference_iso,
            )
            top_id = ranked[0]["offer_id"] if ranked else None
            if top_id != baseline_top:
                flips += 1
        if flips > best_flips:
            best_flips = flips
            best_key = key

    return best_key


def validate_datasets(
    customers_doc: dict[str, Any],
    network_doc: dict[str, Any],
    catalogue: list[dict[str, Any]],
    slots_doc: dict[str, Any] | None = None,
) -> None:
    """Enforce all Appendix C §8 and Milestone 2b invariants (raises AssertionError)."""
    assert customers_doc.get("generated_at") == GENERATED_AT
    assert network_doc.get("generated_at") == GENERATED_AT

    areas = network_doc.get("areas", [])
    assert len(areas) == 30, f"Expected 30 areas, got {len(areas)}"
    area_by_code = {a["postcode_area"]: a for a in areas}
    assert set(area_by_code.keys()) == {f"NC-{i:02d}" for i in range(1, 31)}

    operational = [a for a in areas if a["status"] == "operational"]
    inc_safe = [
        a for a in areas if a["status"] == "incident" and a["safe_to_remediate"] is True
    ]
    inc_unsafe = [
        a
        for a in areas
        if a["status"] == "incident" and a["safe_to_remediate"] is False
    ]
    assert len(operational) == 20, (
        f"Expected 20 operational areas, got {len(operational)}"
    )
    assert all(
        a["safe_to_remediate"] is True and a["incident"] is None for a in operational
    )
    assert len(inc_safe) == 7, f"Expected 7 safe incident areas, got {len(inc_safe)}"
    assert len(inc_unsafe) == 3, (
        f"Expected 3 unsafe incident areas, got {len(inc_unsafe)}"
    )

    # Check pinned areas
    assert area_by_code["NC-07"]["status"] == "incident"
    assert area_by_code["NC-07"]["safe_to_remediate"] is True
    assert area_by_code["NC-07"]["incident"]["incident_id"] == "INC-4471"
    assert area_by_code["NC-07"]["incident"]["type"] == "street_cabinet_fault"
    assert area_by_code["NC-07"]["incident"]["severity"] == "major"
    assert (
        area_by_code["NC-07"]["incident"]["estimated_restoration"]
        == "2026-12-23T12:00:00Z"
    )

    for clean_pin in ("NC-12", "NC-15"):
        assert area_by_code[clean_pin]["status"] == "operational"
        assert area_by_code[clean_pin]["safe_to_remediate"] is True
        assert area_by_code[clean_pin]["incident"] is None

    assert area_by_code["NC-22"]["status"] == "incident"
    assert area_by_code["NC-22"]["safe_to_remediate"] is False
    assert area_by_code["NC-22"]["incident"]["type"] == "fibre_break"
    assert area_by_code["NC-22"]["incident"]["severity"] == "major"

    for area in inc_safe + inc_unsafe:
        inc = area["incident"]
        assert inc is not None
        assert inc["type"] in INCIDENT_TYPES
        eta_dt = _parse_iso_utc(inc["estimated_restoration"])
        hours_ahead = (eta_dt - GENERATED_DT).total_seconds() / 3600.0
        sev = inc["severity"]
        if sev == "minor":
            assert 0 < hours_ahead <= 6.0, f"Minor ETA out of range: {hours_ahead}"
        elif sev == "moderate":
            assert 0 < hours_ahead <= 24.0, f"Moderate ETA out of range: {hours_ahead}"
        elif sev == "major":
            assert 48.0 <= hours_ahead <= 72.0, f"Major ETA out of range: {hours_ahead}"
        else:
            raise AssertionError(f"Unknown severity: {sev}")

    assert len(catalogue) == 8, f"Expected 8 offers, got {len(catalogue)}"
    for offer in catalogue:
        for field in ("requires_facts", "boosted_by_facts", "excluded_if"):
            for pred in offer.get(field, []):
                validate_predicate_syntax(pred)

    customers = customers_doc.get("customers", [])
    assert len(customers) == 50, f"Expected 50 customers, got {len(customers)}"
    cust_by_id = {c["customer_id"]: c for c in customers}
    assert len(cust_by_id) == 50, "Duplicate customer_id detected"

    open_fault_customers = [c for c in customers if c["open_fault"] is not None]
    assert len(open_fault_customers) == 10, (
        f"Expected 10 customers with open_fault, got {len(open_fault_customers)}"
    )
    open_in_incident = [
        c
        for c in open_fault_customers
        if area_by_code[c["postcode_area"]]["status"] == "incident"
    ]
    assert len(open_in_incident) >= 3, (
        f"Expected >=3 open-fault customers in incident areas, got {len(open_in_incident)}"
    )

    empty_facts = 0
    partial_facts = 0
    rich_facts = 0
    within_90_days = 0
    within_90_days_clean = 0

    for cust in customers:
        assert cust["postcode_area"] in area_by_code
        assert ADDRESS_RE.match(cust.get("address", "")), (
            f"Invalid fictional address on {cust['customer_id']}: {cust.get('address')}"
        )
        assert cust["address"].endswith(f", {cust['postcode_area']}")
        assert PHONE_RE.match(cust["contact_phone"]), (
            f"Invalid contact_phone: {cust['contact_phone']}"
        )
        assert cust["contact_email"].endswith(".test"), (
            f"Invalid contact_email: {cust['contact_email']}"
        )

        # Validate offer_history (0-3 entries, valid offer IDs, channels, statuses)
        oh = cust.get("offer_history")
        assert isinstance(oh, list) and 0 <= len(oh) <= 3, (
            f"Invalid offer_history length on {cust['customer_id']}"
        )
        offer_ids_in_cat = {o["offer_id"] for o in catalogue}
        for entry in oh:
            assert entry["offer_id"] in offer_ids_in_cat
            assert entry["channel"] in OFFER_CHANNELS
            assert entry["status"] in {"accepted", "declined"}
            assert _parse_iso_utc(entry["offered_at"]) < GENERATED_DT
            assert isinstance(entry.get("reason"), str) and entry["reason"]

        # Router telemetry schema validation
        router = cust.get("router")
        assert isinstance(router, dict), (
            f"Missing router telemetry on {cust['customer_id']}"
        )
        assert router["model"] == ROUTER_MODEL
        assert isinstance(router["online"], bool)
        assert router["wan_link"] in WAN_LINK_STATES
        assert router["ont_los_led"] in ONT_LOS_STATES
        assert isinstance(router["uptime_hours"], int) and router["uptime_hours"] >= 0
        assert isinstance(router["firmware_updating"], bool)
        assert _parse_iso_utc(router["last_reboot_at"]) <= GENERATED_DT
        assert isinstance(cust.get("marketing_consent"), bool), (
            f"Missing boolean marketing_consent on {cust['customer_id']}"
        )

        d_left = days_until_contract_end(cust)
        assert 1 <= d_left <= 680, f"contract_end_date out of bounds: {d_left} days"
        if d_left <= 90:
            within_90_days += 1
            if cust["open_fault"] is None:
                within_90_days_clean += 1

        facts = cust["context_facts"]
        n_facts = len(facts)
        if n_facts == 0:
            empty_facts += 1
        elif 1 <= n_facts <= 3:
            partial_facts += 1
        else:
            rich_facts += 1

        seen_keys: dict[str, Any] = {}
        for f in facts:
            key = f["key"]
            val = f["value"]
            assert key in FACT_VOCABULARY, f"Invalid fact key: {key}"
            allowed = FACT_VOCABULARY[key]
            assert any(val == a and type(val) is type(a) for a in allowed), (
                f"Invalid fact value {val!r} for key {key!r}"
            )
            assert key not in seen_keys, (
                f"Duplicate fact key {key!r} on {cust['customer_id']}"
            )
            seen_keys[key] = val

        assert not _has_contradictory_facts(seen_keys), (
            f"Contradictory facts on {cust['customer_id']}: {seen_keys}"
        )

    assert empty_facts == 30, f"Expected 30 empty profiles, got {empty_facts}"
    assert partial_facts == 15, f"Expected 15 partial profiles, got {partial_facts}"
    assert rich_facts == 5, f"Expected 5 rich profiles, got {rich_facts}"
    assert within_90_days >= 6, (
        f"Expected >=6 contracts within 90d, got {within_90_days}"
    )
    assert within_90_days_clean >= 2

    # Check all 4 pinned fixtures
    c1 = cust_by_id["NC-100001"]
    assert c1["display_name"] == "Priya Lindqvist"
    assert c1["postcode_area"] == "NC-07"
    assert c1["open_fault"]["fault_code"] == "SLOW_EVENING_SPEEDS"
    assert c1["plan"]["plan_id"] == "fibre_standard"
    assert c1["contract_end_date"] == "2027-08-31"
    assert c1["context_facts"] == []

    c2 = cust_by_id["NC-100002"]
    assert c2["display_name"] == "Tomas Brennan"
    assert c2["postcode_area"] == "NC-12"
    assert c2["open_fault"] is None
    assert c2["plan"]["plan_id"] == "fibre_standard"
    assert c2["contract_end_date"] == "2027-09-30"
    c2_facts = {f["key"]: f["value"] for f in c2["context_facts"]}
    assert c2_facts == {
        "dead_zones": "one_room",
        "works_from_home": True,
        "runs_business": False,
    }

    c3 = cust_by_id["NC-100003"]
    assert c3["display_name"] == "Anneke Ross"
    assert c3["postcode_area"] == "NC-22"
    assert c3["open_fault"]["fault_code"] == "TOTAL_LOSS_OF_SERVICE"
    assert c3["plan"]["plan_id"] == "fibre_standard"
    assert c3["contract_end_date"] == "2027-10-31"
    assert c3["context_facts"] == []

    c4 = cust_by_id["NC-100004"]
    assert c4["display_name"] == "David Okafor"
    assert c4["postcode_area"] == "NC-15"
    assert c4["open_fault"]["fault_code"] == "TOTAL_LOSS_OF_SERVICE"
    assert c4["plan"]["plan_id"] == "fibre_standard"
    assert c4["contract_end_date"] == "2027-11-30"
    assert c4["context_facts"] == []
    assert c4["router"]["model"] == ROUTER_MODEL
    assert c4["router"]["online"] is False
    assert c4["router"]["wan_link"] == "down"
    assert c4["router"]["led_state"] == "broadband_solid_red"
    assert c4["router"]["ont_los_led"] == "flashing_red"
    assert c4["router"]["firmware_updating"] is False
    assert c4["address"] == "14 Meadowbank Lane, NC-15"
    assert [e["offer_id"] for e in c4["offer_history"]] == [
        "contract_renewal",
        "smart_home_bundle",
    ]
    assert [e["status"] for e in c4["offer_history"]] == ["accepted", "declined"]

    for pinned_id in ("NC-100001", "NC-100002", "NC-100003", "NC-100004"):
        assert cust_by_id[pinned_id]["marketing_consent"] is True
    opted_out = [c for c in customers if c["marketing_consent"] is False]
    assert 5 <= len(opted_out) <= 15, (
        f"Expected ~20% of generated customers opted out, got {len(opted_out)}"
    )

    # Offer eligibility coverage across clean customers
    clean_customers = [c for c in customers if c["open_fault"] is None]
    covered_offers: set[str] = set()
    for cust in clean_customers:
        for offer in rank_eligible_offers(cust, catalogue):
            covered_offers.add(offer["offer_id"])
    expected_offer_ids = {o["offer_id"] for o in catalogue}
    missing_offers = expected_offer_ids - covered_offers
    assert not missing_offers, (
        f"Offers with zero eligible clean-line customers: {sorted(missing_offers)}"
    )

    # NC-100002 exact eligible set and gap question invariant
    c2_eligible = [o["offer_id"] for o in rank_eligible_offers(c2, catalogue)]
    assert set(c2_eligible) == {"wfh_priority", "mesh_upgrade"}, (
        f"NC-100002 eligible set mismatch: {c2_eligible}"
    )
    assert c2_eligible[0] == "wfh_priority"
    gap_key = simulate_context_gap(c2, catalogue)
    assert gap_key == "property_size", (
        f"Expected NC-100002 gap key 'property_size', got {gap_key!r}"
    )

    if slots_doc is not None:
        assert slots_doc.get("generated_at") == GENERATED_AT
        slots = slots_doc.get("slots", [])
        assert len(slots) == 300, (
            f"Expected 300 slots (30 areas * 5d * 2), got {len(slots)}"
        )
        expected_dates = {
            (GENERATED_DT.date() + dt.timedelta(days=d)).isoformat()
            for d in range(1, 6)
        }
        seen_slot_ids: set[str] = set()
        for s in slots:
            assert s["slot_id"] not in seen_slot_ids
            seen_slot_ids.add(s["slot_id"])
            assert s["postcode_area"] in area_by_code
            assert s["date"] in expected_dates
            assert s["window"] in {"AM", "PM"}
            if s["window"] == "AM":
                assert s["start_time"] == "08:00" and s["end_time"] == "13:00"
            else:
                assert s["start_time"] == "13:00" and s["end_time"] == "18:00"


def render_all() -> tuple[str, str, list[dict[str, Any]]]:
    """Generate JSON strings in memory and validate against ``offer_catalogue.json``."""
    customers_str, network_str, _, catalogue = render_all_with_slots()
    return customers_str, network_str, catalogue


def render_all_with_slots() -> tuple[str, str, str, list[dict[str, Any]]]:
    """Generate customers, network status, and engineer slots JSON strings in memory."""
    rng = random.Random(SEED)
    catalogue = json.loads(OFFER_CATALOGUE_PATH.read_text(encoding="utf-8"))
    network_doc = generate_network_status(rng)
    customers_doc = generate_customers(rng, network_doc, catalogue)
    slots_doc = generate_engineer_slots(rng)

    validate_datasets(customers_doc, network_doc, catalogue, slots_doc)

    network_bytes = json.dumps(network_doc, indent=2) + "\n"
    customers_bytes = json.dumps(customers_doc, indent=2) + "\n"
    slots_bytes = json.dumps(slots_doc, indent=2) + "\n"
    return customers_bytes, network_bytes, slots_bytes, catalogue


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate or verify synthetic Nimbus Connect datasets."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify committed JSON files match deterministic output without writing.",
    )
    args = parser.parse_args(argv)

    customers_str, network_str, slots_str, _ = render_all_with_slots()
    customers_str_2, network_str_2, slots_str_2, _ = render_all_with_slots()
    if (
        customers_str != customers_str_2
        or network_str != network_str_2
        or slots_str != slots_str_2
    ):
        sys.stderr.write("ERROR: Generator output is not deterministic across runs.\n")
        return 1

    if args.check:
        for path, expected, label in (
            (CUSTOMERS_PATH, customers_str, "data/customers.json"),
            (NETWORK_STATUS_PATH, network_str, "data/network_status.json"),
            (ENGINEER_SLOTS_PATH, slots_str, "data/engineer_slots.json"),
        ):
            if not path.exists():
                sys.stderr.write(f"ERROR: Missing {label}. Run `make generate-data`.\n")
                return 1
            if path.read_text(encoding="utf-8") != expected:
                sys.stderr.write(
                    f"ERROR: {label} differs from deterministic generator output.\n"
                )
                return 1
        sys.stdout.write(
            "OK: Synthetic datasets validated and byte-identical to deterministic seed.\n"
        )
        return 0

    NETWORK_STATUS_PATH.write_text(network_str, encoding="utf-8")
    CUSTOMERS_PATH.write_text(customers_str, encoding="utf-8")
    ENGINEER_SLOTS_PATH.write_text(slots_str, encoding="utf-8")
    sys.stdout.write(
        f"Wrote {NETWORK_STATUS_PATH.relative_to(DATA_DIR.parent)} (30 areas), "
        f"{CUSTOMERS_PATH.relative_to(DATA_DIR.parent)} (50 customers), and "
        f"{ENGINEER_SLOTS_PATH.relative_to(DATA_DIR.parent)} (300 slots).\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
