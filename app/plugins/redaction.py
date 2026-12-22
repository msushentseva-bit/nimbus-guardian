"""PII redaction utilities run before logging or persisting any customer text.

Scrubs:
- Phone numbers (including Ofcom UK drama range ``+44 7700 900xxx`` and common
  UK/international formats) -> ``[REDACTED_PHONE]``
- Email addresses (including RFC 2606 ``.test``) -> ``[REDACTED_EMAIL]``
- Full UK postcodes (e.g. ``SW1A 1AA``) -> ``[REDACTED_POSTCODE]``
- Six-digit Nimbus Connect account IDs (``NC-100001``) inside free text ->
  ``[REDACTED_ACCOUNT_ID]``

Explicitly preserves two-digit fictional postcode area codes (``NC-01``..``NC-30``)
used for network status lookups, as well as ISO-8601 timestamps and slot IDs.

An optional Google Cloud Sensitive Data Protection (Cloud DLP) second pass runs
when ``ENABLE_CLOUD_DLP=true``.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from app.config import get_config

logger = logging.getLogger(__name__)

# Email addresses
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}\b")

# UK & international phone numbers (avoids ISO dates like 2026-12-21 and slot IDs)
_PHONE_RE = re.compile(
    r"(?<!\w)"
    r"(?:"
    r"\+\d{1,3}[\s.-]?(?:\(0\)[\s.-]?)?(?:\d[\s.-]?){8,13}\d"
    r"|"
    r"0(?:7\d{3}|[123]\d{2,3})[\s.-]?\d{3}[\s.-]?\d{3,4}"
    r"|"
    r"\(\d{3}\)[\s.-]?\d{3}[\s.-]?\d{4}"
    r")"
    r"(?!\w)"
)

# Full UK postcodes (outward + inward code, e.g. SW1A 1AA, M1 1AE, EC1A 1BB)
_UK_POSTCODE_RE = re.compile(
    r"\b(?:[A-Z]{1,2}\d[A-Z\d]?)\s+\d[A-Z]{2}\b",
    re.IGNORECASE,
)

# Six-digit Nimbus Connect account IDs in free text (preserves NC-01..NC-30 area codes)
_ACCOUNT_ID_RE = re.compile(r"\bNC-\d{6}\b", re.IGNORECASE)

# Street addresses (e.g. '14 Meadowbank Lane', '28 Willowbrook Way') — preserves ', NC-15'
_STREET_ADDRESS_RE = re.compile(
    r"\b\d{1,4}\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2}\s+"
    r"(?:Lane|Way|Crescent|Rise|Close|Terrace|Walk|Grove|Drive|Gardens|Avenue|Road|Mews|Court|Place|Street)\b",
    re.IGNORECASE,
)

# Structural keys whose values should be stripped entirely if ever passed to scrub_mapping
_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "address",
        "contact_phone",
        "contact_email",
        "phone",
        "email",
        "password",
        "pin",
    }
)


def _scrub_with_cloud_dlp(text: str, project_id: str) -> str:
    """Optional second pass via Google Cloud Sensitive Data Protection (Cloud DLP)."""
    if not project_id:
        logger.warning(
            "ENABLE_CLOUD_DLP is true but GOOGLE_CLOUD_PROJECT is unset; skipping DLP pass."
        )
        return text
    try:
        from google.cloud import dlp_v2

        client = dlp_v2.DlpServiceClient()
        parent = f"projects/{project_id}/locations/global"
        inspect_config = {
            "info_types": [
                {"name": "PHONE_NUMBER"},
                {"name": "EMAIL_ADDRESS"},
                {"name": "CREDIT_CARD_NUMBER"},
                {"name": "UK_NATIONAL_INSURANCE_NUMBER"},
            ]
        }
        deidentify_config = {
            "info_type_transformations": {
                "transformations": [
                    {"primitive_transformation": {"replace_with_info_type_config": {}}}
                ]
            }
        }
        response = client.deidentify_content(
            request={
                "parent": parent,
                "inspect_config": inspect_config,
                "deidentify_config": deidentify_config,
                "item": {"value": text},
            }
        )
        return response.item.value or text
    except Exception:
        logger.warning(
            "Cloud DLP deidentification pass failed; falling back to regex redaction.",
            exc_info=True,
        )
        return text


def scrub_text(
    text: str,
    *,
    scrub_account_ids: bool = True,
    use_cloud_dlp: bool | None = None,
) -> str:
    """Scrub PII from free text before logging or persisting.

    Preserves 2-digit fictional postcode area codes (``NC-01``..``NC-30``).
    """
    if not text:
        return text

    scrubbed = _EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    scrubbed = _PHONE_RE.sub("[REDACTED_PHONE]", scrubbed)
    scrubbed = _UK_POSTCODE_RE.sub("[REDACTED_POSTCODE]", scrubbed)
    scrubbed = _STREET_ADDRESS_RE.sub("[REDACTED_ADDRESS]", scrubbed)
    if scrub_account_ids:
        scrubbed = _ACCOUNT_ID_RE.sub("[REDACTED_ACCOUNT_ID]", scrubbed)

    cfg = get_config()
    dlp_enabled = cfg.enable_cloud_dlp if use_cloud_dlp is None else use_cloud_dlp
    if dlp_enabled:
        scrubbed = _scrub_with_cloud_dlp(scrubbed, cfg.google_cloud_project)

    return scrubbed


def contains_pii(text: str, *, check_account_ids: bool = False) -> bool:
    """Return ``True`` if ``text`` contains unredacted phone, email, or UK postcode PII."""
    if not text:
        return False
    if (
        _EMAIL_RE.search(text)
        or _PHONE_RE.search(text)
        or _UK_POSTCODE_RE.search(text)
        or _STREET_ADDRESS_RE.search(text)
    ):
        return True
    if check_account_ids and _ACCOUNT_ID_RE.search(text):
        return True
    return False


def scrub_value(value: Any, *, scrub_account_ids: bool = True) -> Any:
    """Recursively scrub PII from strings inside nested dicts, lists, and tuples."""
    if isinstance(value, str):
        return scrub_text(value, scrub_account_ids=scrub_account_ids)
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if str(k).lower() in _SENSITIVE_KEYS:
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = scrub_value(v, scrub_account_ids=scrub_account_ids)
        return cleaned
    if isinstance(value, list):
        return [
            scrub_value(item, scrub_account_ids=scrub_account_ids) for item in value
        ]
    if isinstance(value, tuple):
        return tuple(
            scrub_value(item, scrub_account_ids=scrub_account_ids) for item in value
        )
    return value
