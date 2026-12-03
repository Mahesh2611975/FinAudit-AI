"""Deterministic, evidence-quality confidence for locations.

Confidence is categorical, not a probability. No numeric score is emitted unless
an explicit scoring methodology is added and tested. Missing or invalid evidence
is ``unknown``; it is never treated as low fraud risk.
"""
from __future__ import annotations

from typing import Any

CONFIDENCE_LEVELS = ("high", "medium", "low", "unknown", "invalid")

# Deterministic evidence-quality ranking. This is not fraud probability.
_SOURCE_CONFIDENCE = {
    "csv_coordinates": "high",
    "geocoding": "medium",
    "geocoded": "medium",
    "nominatim": "medium",
    "geocode_cache": "medium",
    "atm_terminal": "medium",
    "pos_terminal": "medium",
    "merchant_reference": "medium",
    "merchant": "medium",
    "terminal": "medium",
    "csv_address": "medium",
    "address": "medium",
    "csv_city": "low",
    "city": "low",
    "named_only": "low",
    "stored": "high",
    "alert": "medium",
    "unavailable": "unknown",
    "invalid": "invalid",
    "invalid_coordinates": "invalid",
    "ambiguous": "unknown",
    "": "unknown",
}


def confidence_for_location(
    *,
    location_source: str | None,
    location_precision: str | None = None,
    location_status: str | None = None,
    has_valid_coordinates: bool = False,
    has_address: bool = False,
    has_city_level: bool = False,
) -> str:
    """Return deterministic evidence-quality confidence.

    Accepted values are ``high``, ``medium``, ``low``, ``unknown`` and
    ``invalid``. A categorical value is only emitted for evidence classes that
    are explicitly mapped; no percentage is fabricated.
    """
    status = str(location_status or "").strip().lower()
    if status in {"invalid", "invalid_coordinates"}:
        return "invalid"
    if status in {"ambiguous"}:
        return "unknown"
    if has_valid_coordinates:
        return "high"
    source = str(location_source or "").strip().lower()
    if source in _SOURCE_CONFIDENCE:
        return _SOURCE_CONFIDENCE[source]
    precision = str(location_precision or "").strip().lower()
    if precision == "coordinate":
        return "high"
    if precision in {"address", "terminal", "merchant"}:
        return "medium"
    if precision == "city":
        return "low"
    if has_address:
        return "medium"
    if has_city_level:
        return "low"
    return "unknown"


def location_display_label(
    *,
    address: str | None = None,
    city: str | None = None,
    state: str | None = None,
    country: str | None = None,
    location_status: str | None = None,
) -> str:
    """Human-readable location label without inventing missing values."""
    parts = [p for p in (address, city, state, country) if p and str(p).strip()]
    if parts:
        return ", ".join(str(p).strip() for p in parts)
    if str(location_status or "").lower() == "invalid_coordinates" or str(location_status or "").lower() == "invalid":
        return "Invalid location evidence"
    if str(location_status or "").lower() == "ambiguous":
        return "Ambiguous location"
    return "Location unavailable"


def _truthy(value: Any) -> bool:
    return value is not None and str(value).strip() != ""
