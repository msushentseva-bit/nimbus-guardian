"""Pluggable durable customer profile store (SQLite local default + Firestore in GCP).

Stores customer account metadata (``marketing_consent``, ``open_fault`` status,
``offer_history``, ``requested_offer_ids``, and ``initial_fact_keys``) plus durable
usage facts persisted asynchronously across sessions.

Privacy boundary: ``get_customer()`` NEVER returns raw ``address``,
``contact_phone``, or ``contact_email`` to any LLM tool, and every ``source_quote``
is scrubbed via ``redaction.scrub_text`` before writing. Display-only CDP fields
are accessed exclusively by the local UI server via ``get_cdp_display_fields()``.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import logging
import sqlite3
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.config import DATA_DIR, PROJECT_ROOT, get_config
from app.memory.working_context import validate_and_coerce_fact
from app.plugins.redaction import scrub_text

logger = logging.getLogger(__name__)

DEFAULT_SEED_PATH = DATA_DIR / "customers.json"
OFFER_CATALOGUE_PATH = DATA_DIR / "offer_catalogue.json"
DECLINE_COOLDOWN_DAYS = 90


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: str) -> dt.datetime:
    cleaned = raw.strip()
    if len(cleaned) == 10:
        return dt.datetime.fromisoformat(f"{cleaned}T00:00:00+00:00")
    return dt.datetime.fromisoformat(cleaned.replace("Z", "+00:00"))


@functools.lru_cache(maxsize=2)
def _load_offer_lookup() -> dict[str, dict[str, Any]]:
    if not OFFER_CATALOGUE_PATH.exists():
        return {}
    items = json.loads(OFFER_CATALOGUE_PATH.read_text(encoding="utf-8"))
    return {o["offer_id"]: o for o in items}


def _normalize_history_status(status: str) -> str:
    s = status.strip().lower()
    if s in {"accepted", "confirmed", "noted", "approved"}:
        return "accepted"
    if s == "declined":
        return "declined"
    return s


def _is_within_decline_cooldown(
    offered_at: str,
    reference_iso: str,
    cooldown_days: int = DECLINE_COOLDOWN_DAYS,
) -> bool:
    try:
        offered_dt = _parse_iso_utc(offered_at)
        ref_dt = _parse_iso_utc(reference_iso)
    except ValueError:
        return True
    days_ago = (ref_dt - offered_dt).days
    # Live session declines (offered_dt >= ref_dt -> days_ago <= 0) are also in cooldown
    return days_ago <= cooldown_days


def compute_suppressed_from_history(
    offer_history: list[dict[str, Any]],
    extra_statuses: dict[str, str] | None = None,
    *,
    reference_iso: str = "2026-12-21T06:00:00Z",
    cooldown_days: int = DECLINE_COOLDOWN_DAYS,
) -> set[str]:
    """Return offer_ids that are already accepted/requested or within 90d decline cooldown."""
    latest_by_offer: dict[str, dict[str, Any]] = {}
    for entry in offer_history:
        oid = str(entry.get("offer_id", "")).strip().lower()
        if not oid:
            continue
        prev = latest_by_offer.get(oid)
        if prev is None or str(entry.get("offered_at", "")) >= str(
            prev.get("offered_at", "")
        ):
            latest_by_offer[oid] = entry

    suppressed: set[str] = set()
    for oid, entry in latest_by_offer.items():
        norm_st = _normalize_history_status(str(entry.get("status", "")))
        if norm_st in {"accepted", "requested"}:
            suppressed.add(oid)
        elif norm_st == "declined" and _is_within_decline_cooldown(
            str(entry.get("offered_at", "")),
            reference_iso,
            cooldown_days=cooldown_days,
        ):
            suppressed.add(oid)

    for oid, st in (extra_statuses or {}).items():
        norm_st = _normalize_history_status(st)
        if norm_st in {"accepted", "requested", "declined"}:
            suppressed.add(oid.strip().lower())

    return suppressed


def _sanitize_fact(raw: dict[str, Any]) -> dict[str, Any] | None:
    key = str(raw.get("key", "")).strip().lower()
    ok, canonical_val, _ = validate_and_coerce_fact(key, raw.get("value"))
    if not ok:
        return None
    clean_quote = scrub_text(str(raw.get("source_quote", "")).strip())[:300]
    return {
        "key": key,
        "value": canonical_val,
        "source_quote": clean_quote,
        "captured_at": str(raw.get("captured_at") or _utc_now_iso()),
        "confidence": float(max(0.0, min(1.0, float(raw.get("confidence", 0.9))))),
    }


def _strip_pii_fields(record: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(record)
    cleaned.pop("address", None)
    cleaned.pop("contact_phone", None)
    cleaned.pop("contact_email", None)
    return cleaned


class ProfileStore(ABC):
    """Abstract durable profile store interface."""

    @abstractmethod
    def get_customer(self, customer_id: str) -> dict[str, Any] | None:
        """Return safe customer profile record (never includes address/phone/email)."""

    @abstractmethod
    def get_cdp_display_fields(self, customer_id: str) -> dict[str, str]:
        """Return UI-only CDP display fields (address, contact_phone, contact_email)."""

    @abstractmethod
    def get_facts(self, customer_id: str) -> list[dict[str, Any]]:
        """Return durable context facts stored for ``customer_id``."""

    @abstractmethod
    def upsert_facts(
        self, customer_id: str, facts: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Scrub, deduplicate/merge, and durably persist facts for ``customer_id``."""

    @abstractmethod
    def resolve_open_fault(
        self, customer_id: str, resolution: str = "diagnostic_resolved"
    ) -> bool:
        """Clear ``open_fault`` on ``customer_id`` and return ``True`` if updated."""

    @abstractmethod
    def record_offer_action(
        self,
        customer_id: str,
        offer_id: str,
        status: str = "requested",
        *,
        channel: str = "chat",
        reason: str = "",
    ) -> list[str]:
        """Persist an offer outcome into CVM ``offer_history`` and return suppressed IDs."""

    @abstractmethod
    def get_offer_history(self, customer_id: str) -> list[dict[str, Any]]:
        """Return chronological CVM ``offer_history`` entries for ``customer_id``."""

    @abstractmethod
    def get_requested_offer_ids(self, customer_id: str) -> list[str]:
        """Return sorted list of ``offer_id``s suppressed (accepted or 90d cooldown)."""

    @abstractmethod
    def get_offer_statuses(self, customer_id: str) -> dict[str, str]:
        """Return mapping of ``offer_id -> status`` recorded in active session/actions."""

    @abstractmethod
    def get_initial_fact_keys(self, customer_id: str) -> list[str]:
        """Return fact keys that were pre-seeded on initial account creation."""

    @abstractmethod
    def reset_all(self) -> None:
        """Reset durable profile store back to initial deterministic seed state (demo-only)."""


class SqliteProfileStore(ProfileStore):
    """SQLite-backed durable profile store lazily seeded from ``data/customers.json``."""

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        seed_path: Path = DEFAULT_SEED_PATH,
    ) -> None:
        cfg = get_config()
        resolved = Path(db_path) if db_path is not None else Path(cfg.sqlite_db_path)
        if not resolved.is_absolute():
            resolved = PROJECT_ROOT / resolved
        self.db_path = resolved
        self.seed_path = seed_path
        self._cdp_cache: dict[str, dict[str, str]] | None = None
        self._ensure_initialized()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_initialized(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS customers (
                    customer_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    postcode_area TEXT NOT NULL,
                    plan_json TEXT NOT NULL,
                    contract_end_date TEXT NOT NULL,
                    customer_since TEXT NOT NULL,
                    open_fault_json TEXT,
                    fault_history_json TEXT NOT NULL,
                    offer_history_json TEXT NOT NULL DEFAULT '[]',
                    router_json TEXT NOT NULL,
                    marketing_consent INTEGER NOT NULL DEFAULT 1,
                    initial_fact_keys_json TEXT NOT NULL DEFAULT '[]',
                    generated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS customer_facts (
                    customer_id TEXT NOT NULL,
                    fact_key TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    source_quote TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    PRIMARY KEY (customer_id, fact_key),
                    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
                );

                CREATE TABLE IF NOT EXISTS customer_offer_history (
                    customer_id TEXT NOT NULL,
                    offer_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (customer_id, offer_id),
                    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
                );
                """
            )
            # Ensure offer_history_json column exists if upgrading an older local DB
            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(customers)").fetchall()
            }
            if "offer_history_json" not in cols:
                conn.execute(
                    "ALTER TABLE customers ADD COLUMN offer_history_json TEXT NOT NULL DEFAULT '[]'"
                )

            existing = conn.execute("SELECT COUNT(*) AS n FROM customers").fetchone()[
                "n"
            ]
            if existing == 0 and self.seed_path.exists():
                self._seed_from_json(conn)

    def _seed_from_json(self, conn: sqlite3.Connection) -> None:
        doc = json.loads(self.seed_path.read_text(encoding="utf-8"))
        generated_at = str(doc.get("generated_at", "2026-12-21T06:00:00Z"))
        for cust in doc.get("customers", []):
            initial_keys = sorted(f["key"] for f in cust.get("context_facts", []))
            conn.execute(
                """
                INSERT OR IGNORE INTO customers (
                    customer_id, display_name, postcode_area, plan_json,
                    contract_end_date, customer_since, open_fault_json,
                    fault_history_json, offer_history_json, router_json,
                    marketing_consent, initial_fact_keys_json, generated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cust["customer_id"],
                    cust["display_name"],
                    cust["postcode_area"],
                    json.dumps(cust["plan"]),
                    cust["contract_end_date"],
                    cust["customer_since"],
                    json.dumps(cust["open_fault"]) if cust.get("open_fault") else None,
                    json.dumps(cust.get("fault_history", [])),
                    json.dumps(cust.get("offer_history", [])),
                    json.dumps(cust.get("router", {})),
                    1 if cust.get("marketing_consent", True) else 0,
                    json.dumps(initial_keys),
                    generated_at,
                ),
            )
            for fact in cust.get("context_facts", []):
                sanitized = _sanitize_fact(fact)
                if sanitized is None:
                    continue
                conn.execute(
                    """
                    INSERT OR IGNORE INTO customer_facts (
                        customer_id, fact_key, value_json, source_quote,
                        captured_at, confidence
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cust["customer_id"],
                        sanitized["key"],
                        json.dumps(sanitized["value"]),
                        sanitized["source_quote"],
                        sanitized["captured_at"],
                        sanitized["confidence"],
                    ),
                )
        conn.commit()

    def get_cdp_display_fields(self, customer_id: str) -> dict[str, str]:
        norm_cust = customer_id.strip().upper()
        if self._cdp_cache is None:
            self._cdp_cache = {}
            if self.seed_path.exists():
                doc = json.loads(self.seed_path.read_text(encoding="utf-8"))
                for c in doc.get("customers", []):
                    self._cdp_cache[c["customer_id"]] = {
                        "address": str(c.get("address", "")),
                        "contact_phone": str(c.get("contact_phone", "")),
                        "contact_email": str(c.get("contact_email", "")),
                    }
        return dict(
            self._cdp_cache.get(
                norm_cust,
                {"address": "", "contact_phone": "", "contact_email": ""},
            )
        )

    def get_customer(self, customer_id: str) -> dict[str, Any] | None:
        norm_cust = customer_id.strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM customers WHERE customer_id = ?", (norm_cust,)
            ).fetchone()
            if row is None:
                return None
            facts = self._read_facts_conn(conn, norm_cust)
            offer_history = json.loads(row["offer_history_json"] or "[]")
            action_statuses = self._read_action_statuses_conn(conn, norm_cust)
            ref_iso = str(row["generated_at"] or "2026-12-21T06:00:00Z")
            suppressed = sorted(
                compute_suppressed_from_history(
                    offer_history,
                    action_statuses,
                    reference_iso=ref_iso,
                )
            )
            return {
                "customer_id": row["customer_id"],
                "display_name": row["display_name"],
                "postcode_area": row["postcode_area"],
                "plan": json.loads(row["plan_json"]),
                "contract_end_date": row["contract_end_date"],
                "customer_since": row["customer_since"],
                "open_fault": (
                    json.loads(row["open_fault_json"])
                    if row["open_fault_json"]
                    else None
                ),
                "fault_history": json.loads(row["fault_history_json"]),
                "offer_history": offer_history,
                "router": json.loads(row["router_json"]),
                "marketing_consent": bool(row["marketing_consent"]),
                "initial_fact_keys": json.loads(row["initial_fact_keys_json"]),
                "requested_offer_ids": suppressed,
                "context_facts": facts,
                "generated_at": ref_iso,
            }

    def _read_facts_conn(
        self, conn: sqlite3.Connection, customer_id: str
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT fact_key, value_json, source_quote, captured_at, confidence
            FROM customer_facts
            WHERE customer_id = ?
            ORDER BY fact_key ASC
            """,
            (customer_id,),
        ).fetchall()
        return [
            {
                "key": r["fact_key"],
                "value": json.loads(r["value_json"]),
                "source_quote": r["source_quote"],
                "captured_at": r["captured_at"],
                "confidence": float(r["confidence"]),
            }
            for r in rows
        ]

    def _read_action_statuses_conn(
        self, conn: sqlite3.Connection, customer_id: str
    ) -> dict[str, str]:
        rows = conn.execute(
            "SELECT offer_id, status FROM customer_offer_history WHERE customer_id = ?",
            (customer_id,),
        ).fetchall()
        return {r["offer_id"]: r["status"] for r in rows}

    def get_facts(self, customer_id: str) -> list[dict[str, Any]]:
        norm_cust = customer_id.strip().upper()
        with self._connect() as conn:
            return self._read_facts_conn(conn, norm_cust)

    def upsert_facts(
        self, customer_id: str, facts: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        norm_cust = customer_id.strip().upper()
        with self._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM customers WHERE customer_id = ?", (norm_cust,)
            ).fetchone()
            if exists is None:
                return []

            existing_by_key = {
                f["key"]: f for f in self._read_facts_conn(conn, norm_cust)
            }
            for raw in facts:
                sanitized = _sanitize_fact(raw)
                if sanitized is None:
                    continue
                key = sanitized["key"]
                prev = existing_by_key.get(key)
                if (
                    prev is not None
                    and prev["value"] == sanitized["value"]
                    and sanitized["captured_at"] <= prev["captured_at"]
                    and sanitized["confidence"] <= prev["confidence"]
                ):
                    continue
                conn.execute(
                    """
                    INSERT INTO customer_facts (
                        customer_id, fact_key, value_json, source_quote,
                        captured_at, confidence
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(customer_id, fact_key) DO UPDATE SET
                        value_json = excluded.value_json,
                        source_quote = excluded.source_quote,
                        captured_at = excluded.captured_at,
                        confidence = excluded.confidence
                    """,
                    (
                        norm_cust,
                        key,
                        json.dumps(sanitized["value"]),
                        sanitized["source_quote"],
                        sanitized["captured_at"],
                        sanitized["confidence"],
                    ),
                )
                existing_by_key[key] = sanitized
            conn.commit()
            return self._read_facts_conn(conn, norm_cust)

    def resolve_open_fault(
        self, customer_id: str, resolution: str = "diagnostic_resolved"
    ) -> bool:
        norm_cust = customer_id.strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT open_fault_json, fault_history_json, router_json FROM customers WHERE customer_id = ?",
                (norm_cust,),
            ).fetchone()
            if row is None:
                return False
            open_fault = (
                json.loads(row["open_fault_json"]) if row["open_fault_json"] else None
            )
            history = json.loads(row["fault_history_json"])
            router = dict(json.loads(row["router_json"] or "{}"))
            now_iso = _utc_now_iso()
            if open_fault is not None:
                history.append(
                    {
                        "fault_code": open_fault["fault_code"],
                        "raised_at": open_fault.get("raised_at", now_iso),
                        "resolved_at": now_iso,
                        "resolution": resolution,
                    }
                )
            router.update(
                {
                    "online": True,
                    "wan_link": "up",
                    "led_state": "broadband_solid_green",
                    "ont_los_led": "off",
                    "firmware_updating": False,
                    "uptime_hours": max(1, int(router.get("uptime_hours") or 0)),
                }
            )
            conn.execute(
                """
                UPDATE customers
                SET open_fault_json = NULL, fault_history_json = ?, router_json = ?
                WHERE customer_id = ?
                """,
                (json.dumps(history), json.dumps(router), norm_cust),
            )
            conn.commit()
            return True

    def record_offer_action(
        self,
        customer_id: str,
        offer_id: str,
        status: str = "requested",
        *,
        channel: str = "chat",
        reason: str = "",
    ) -> list[str]:
        norm_cust = customer_id.strip().upper()
        norm_offer = offer_id.strip().lower()
        clean_status = status.strip().lower()
        now_iso = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT offer_history_json, generated_at FROM customers WHERE customer_id = ?",
                (norm_cust,),
            ).fetchone()
            if row is None:
                return []

            conn.execute(
                """
                INSERT INTO customer_offer_history (
                    customer_id, offer_id, status, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(customer_id, offer_id) DO UPDATE SET
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (norm_cust, norm_offer, clean_status, now_iso),
            )

            history = list(json.loads(row["offer_history_json"] or "[]"))
            hist_status = _normalize_history_status(clean_status)
            if hist_status in {"accepted", "declined"}:
                cat_meta = _load_offer_lookup().get(norm_offer, {})
                offer_name = str(cat_meta.get("name", norm_offer))
                cost = float(cat_meta.get("monthly_cost_gbp", 0.0))
                default_note = (
                    "Confirmed in live support chat"
                    if hist_status == "accepted"
                    else "Declined in live support chat"
                )
                clean_reason = (
                    scrub_text(reason.strip())[:160] if reason.strip() else default_note
                )
                history.append(
                    {
                        "offer_id": norm_offer,
                        "offer_name": offer_name,
                        "monthly_cost_gbp": cost,
                        "offered_at": now_iso,
                        "channel": channel
                        if channel in {"chat", "email", "app"}
                        else "chat",
                        "status": hist_status,
                        "reason": clean_reason,
                    }
                )
                conn.execute(
                    "UPDATE customers SET offer_history_json = ? WHERE customer_id = ?",
                    (json.dumps(history), norm_cust),
                )

            conn.commit()
            action_statuses = self._read_action_statuses_conn(conn, norm_cust)
            ref_iso = str(row["generated_at"] or "2026-12-21T06:00:00Z")
            return sorted(
                compute_suppressed_from_history(
                    history, action_statuses, reference_iso=ref_iso
                )
            )

    def get_offer_history(self, customer_id: str) -> list[dict[str, Any]]:
        norm_cust = customer_id.strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT offer_history_json FROM customers WHERE customer_id = ?",
                (norm_cust,),
            ).fetchone()
            if row is None:
                return []
            return list(json.loads(row["offer_history_json"] or "[]"))

    def get_requested_offer_ids(self, customer_id: str) -> list[str]:
        cust = self.get_customer(customer_id)
        return list(cust.get("requested_offer_ids", [])) if cust else []

    def get_offer_statuses(self, customer_id: str) -> dict[str, str]:
        norm_cust = customer_id.strip().upper()
        with self._connect() as conn:
            return self._read_action_statuses_conn(conn, norm_cust)

    def get_initial_fact_keys(self, customer_id: str) -> list[str]:
        norm_cust = customer_id.strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT initial_fact_keys_json FROM customers WHERE customer_id = ?",
                (norm_cust,),
            ).fetchone()
            if row is None:
                return []
            return list(json.loads(row["initial_fact_keys_json"]))

    def reset_all(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                DELETE FROM customer_offer_history;
                DELETE FROM customer_facts;
                DELETE FROM customers;
                """
            )
            if self.seed_path.exists():
                self._seed_from_json(conn)


class FirestoreProfileStore(ProfileStore):
    """Google Cloud Firestore (Native mode) durable profile store."""

    def __init__(
        self,
        *,
        project_id: str | None = None,
        database: str | None = None,
        collection_name: str = "guardian_customers",
        seed_path: Path = DEFAULT_SEED_PATH,
    ) -> None:
        cfg = get_config()
        self.project_id = project_id or cfg.google_cloud_project
        self.database = database or cfg.firestore_database
        self.collection_name = collection_name
        self.seed_path = seed_path
        self._client: Any = None
        self._seed_by_id: dict[str, dict[str, Any]] | None = None
        self._cdp_by_id: dict[str, dict[str, str]] | None = None

    def _get_client(self) -> Any:
        if self._client is None:
            from google.cloud import firestore

            self._client = firestore.Client(
                project=self.project_id or None, database=self.database
            )
        return self._client

    def _load_seed(self) -> dict[str, dict[str, Any]]:
        if self._seed_by_id is None:
            doc = json.loads(self.seed_path.read_text(encoding="utf-8"))
            gen_at = str(doc.get("generated_at", "2026-12-21T06:00:00Z"))
            self._seed_by_id = {}
            self._cdp_by_id = {}
            for cust in doc.get("customers", []):
                cid = cust["customer_id"]
                self._cdp_by_id[cid] = {
                    "address": str(cust.get("address", "")),
                    "contact_phone": str(cust.get("contact_phone", "")),
                    "contact_email": str(cust.get("contact_email", "")),
                }
                clean = _strip_pii_fields(cust)
                clean["generated_at"] = gen_at
                clean["initial_fact_keys"] = sorted(
                    f["key"] for f in clean.get("context_facts", [])
                )
                clean["offer_statuses"] = {}
                clean["requested_offer_ids"] = sorted(
                    compute_suppressed_from_history(
                        clean.get("offer_history", []),
                        reference_iso=gen_at,
                    )
                )
                self._seed_by_id[cid] = clean
        return self._seed_by_id

    def get_cdp_display_fields(self, customer_id: str) -> dict[str, str]:
        self._load_seed()
        assert self._cdp_by_id is not None
        return dict(
            self._cdp_by_id.get(
                customer_id.strip().upper(),
                {"address": "", "contact_phone": "", "contact_email": ""},
            )
        )

    def _doc_ref(self, customer_id: str) -> Any:
        return (
            self._get_client()
            .collection(self.collection_name)
            .document(customer_id.strip().upper())
        )

    def get_customer(self, customer_id: str) -> dict[str, Any] | None:
        norm_cust = customer_id.strip().upper()
        ref = self._doc_ref(norm_cust)
        snap = ref.get()
        if snap.exists:
            data = _strip_pii_fields(dict(snap.to_dict() or {}))
            ref_iso = str(data.get("generated_at", "2026-12-21T06:00:00Z"))
            data["requested_offer_ids"] = sorted(
                compute_suppressed_from_history(
                    data.get("offer_history", []),
                    data.get("offer_statuses", {}),
                    reference_iso=ref_iso,
                )
            )
            return data
        seed = self._load_seed().get(norm_cust)
        if seed is None:
            return None
        ref.set(seed)
        return dict(seed)

    def get_facts(self, customer_id: str) -> list[dict[str, Any]]:
        cust = self.get_customer(customer_id)
        if cust is None:
            return []
        return list(cust.get("context_facts", []))

    def upsert_facts(
        self, customer_id: str, facts: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        cust = self.get_customer(customer_id)
        if cust is None:
            return []
        by_key = {f["key"]: f for f in cust.get("context_facts", [])}
        for raw in facts:
            sanitized = _sanitize_fact(raw)
            if sanitized is not None:
                by_key[sanitized["key"]] = sanitized
        merged = [by_key[k] for k in sorted(by_key.keys())]
        self._doc_ref(customer_id).update({"context_facts": merged})
        return merged

    def resolve_open_fault(
        self, customer_id: str, resolution: str = "diagnostic_resolved"
    ) -> bool:
        cust = self.get_customer(customer_id)
        if cust is None:
            return False
        history = list(cust.get("fault_history", []))
        open_fault = cust.get("open_fault")
        if open_fault is not None:
            history.append(
                {
                    "fault_code": open_fault["fault_code"],
                    "raised_at": open_fault.get("raised_at", _utc_now_iso()),
                    "resolved_at": _utc_now_iso(),
                    "resolution": resolution,
                }
            )
        router = dict(cust.get("router") or {})
        router.update(
            {
                "online": True,
                "wan_link": "up",
                "led_state": "broadband_solid_green",
                "ont_los_led": "off",
                "firmware_updating": False,
                "uptime_hours": max(1, int(router.get("uptime_hours") or 0)),
            }
        )
        self._doc_ref(customer_id).update(
            {"open_fault": None, "fault_history": history, "router": router}
        )
        return True

    def record_offer_action(
        self,
        customer_id: str,
        offer_id: str,
        status: str = "requested",
        *,
        channel: str = "chat",
        reason: str = "",
    ) -> list[str]:
        cust = self.get_customer(customer_id)
        if cust is None:
            return []
        norm_offer = offer_id.strip().lower()
        clean_status = status.strip().lower()
        statuses = dict(cust.get("offer_statuses", {}))
        statuses[norm_offer] = clean_status
        history = list(cust.get("offer_history", []))
        hist_status = _normalize_history_status(clean_status)
        if hist_status in {"accepted", "declined"}:
            cat_meta = _load_offer_lookup().get(norm_offer, {})
            history.append(
                {
                    "offer_id": norm_offer,
                    "offer_name": str(cat_meta.get("name", norm_offer)),
                    "monthly_cost_gbp": float(cat_meta.get("monthly_cost_gbp", 0.0)),
                    "offered_at": _utc_now_iso(),
                    "channel": channel
                    if channel in {"chat", "email", "app"}
                    else "chat",
                    "status": hist_status,
                    "reason": scrub_text(reason.strip())[:160]
                    or (
                        "Confirmed in live support chat"
                        if hist_status == "accepted"
                        else "Declined in live support chat"
                    ),
                }
            )
        ref_iso = str(cust.get("generated_at", "2026-12-21T06:00:00Z"))
        suppressed = sorted(
            compute_suppressed_from_history(history, statuses, reference_iso=ref_iso)
        )
        self._doc_ref(customer_id).update(
            {
                "offer_statuses": statuses,
                "offer_history": history,
                "requested_offer_ids": suppressed,
            }
        )
        return suppressed

    def get_offer_history(self, customer_id: str) -> list[dict[str, Any]]:
        cust = self.get_customer(customer_id)
        return list(cust.get("offer_history", [])) if cust else []

    def get_requested_offer_ids(self, customer_id: str) -> list[str]:
        cust = self.get_customer(customer_id)
        return list(cust.get("requested_offer_ids", [])) if cust else []

    def get_offer_statuses(self, customer_id: str) -> dict[str, str]:
        cust = self.get_customer(customer_id)
        if not cust:
            return {}
        return dict(cust.get("offer_statuses", {}))

    def get_initial_fact_keys(self, customer_id: str) -> list[str]:
        cust = self.get_customer(customer_id)
        return list(cust.get("initial_fact_keys", [])) if cust else []

    def reset_all(self) -> None:
        self._seed_by_id = None
        self._cdp_by_id = None


@functools.lru_cache(maxsize=2)
def get_profile_store() -> ProfileStore:
    """Return process-wide durable profile store based on ``PROFILE_STORE_BACKEND``."""
    cfg = get_config()
    if cfg.profile_store_backend == "firestore":
        return FirestoreProfileStore()
    return SqliteProfileStore()
