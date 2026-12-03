"""Detect which location fields are present in a normalized source row.

No inference from amounts, personal names, UPI references, transaction IDs,
IP addresses, user location, or arbitrary defaults. Only explicitly supplied
location fields are read.
"""
from __future__ import annotations

import re
from typing import Any

# Header aliases for location fields (combined with csv_normalizer names by the
# caller; matching here is on already-normalized header names).
ADDRESS_ALIASES = (
    "address", "full_address", "street_address", "location", "location_address",
    "terminal_address", "atm_address", "pos_address", "merchant_address",
    "billing_address", "transaction_address", "address_line_1", "address1",
)
ATM_ID_ALIASES = ("atm_id", "atmid", "atm_code", "atm_number", "terminal_id", "terminalid", "terminal", "term_id")
MERCHANT_ID_ALIASES = ("merchant_id", "merchantid", "merchant_code", "mid", "store_id", "storeid", "shop_id")

LOCATION_FIELD_ALIASES = {
    "latitude": ("latitude", "lat"),
    "longitude": ("longitude", "lng", "lon", "long"),
    "address": ADDRESS_ALIASES,
    "city": ("city", "city_name", "town", "location_city", "transaction_city", "merchant_city", "terminal_city", "atm_city"),
    "state": ("state", "state_name", "province", "region", "transaction_state", "merchant_state", "terminal_state"),
    "country": ("country", "country_name", "transaction_country", "merchant_country", "terminal_country"),
    "atm_id": ATM_ID_ALIASES,
    "terminal_id": ATM_ID_ALIASES,
    "merchant_id": MERCHANT_ID_ALIASES,
    "merchant_name": ("merchant", "merchant_name", "merchantname", "payee_name", "payee", "vendor", "vendor_name"),
}

_NUMBER_IN_TEXT = re.compile(r"[a-z]", re.IGNORECASE)


def normalize_header(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")


def detect_location_fields(columns: list[str]) -> dict[str, list[str]]:
    """Return canonical location field -> matched source columns (no data read)."""
    found: dict[str, list[str]] = {key: [] for key in LOCATION_FIELD_ALIASES}
    normalized = {normalize_header(c): c for c in columns}
    for field, aliases in LOCATION_FIELD_ALIASES.items():
        for alias in aliases:
            if alias in normalized:
                found[field].append(normalized[alias])
    return {k: v for k, v in found.items() if v}


def first_value(row: Any, names: tuple[str, ...]) -> str:
    for name in names:
        value = row.get(name) if hasattr(row, "get") else getattr(row, name, None)
        if value is None:
            continue
        text = str(value).strip()
        if text and text.lower() not in {"nan", "none", "nat", "<na>", "null"}:
            return text
    return ""


def get_field(row: Any, field: str) -> str:
    return first_value(row, LOCATION_FIELD_ALIASES.get(field, (field,)))
