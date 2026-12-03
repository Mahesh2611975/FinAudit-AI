"""Location coordinate + evidence validation.

No location is invented. Coordinates are accepted only when both a valid
latitude and longitude are present, finite, and in range. City/address-level
evidence is kept separate and is never presented as exact transaction
coordinates. Source values are preserved for audit.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

# Provenance (recommended values; no schema change, stored verbatim in output)
LOCATION_SOURCE_VALUES = frozenset({
    "csv_coordinates", "csv_address", "csv_city", "atm_terminal", "pos_terminal",
    "merchant_reference", "alert_derived", "unavailable",
})
LOCATION_PRECISION_VALUES = frozenset({"coordinate", "address", "terminal", "merchant", "city", "unknown"})
LOCATION_STATUS_VALUES = frozenset({"mapped", "pending_geocoding", "geocoded", "unavailable", "invalid", "ambiguous"})

LATITUDE_MIN, LATITUDE_MAX = -90.0, 90.0
LONGITUDE_MIN, LONGITUDE_MAX = -180.0, 180.0


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    try:
        text = str(value).strip()
        if not text or text.lower() in {"nan", "none", "nat", "<na>", "null"}:
            return None
        number = float(text.replace(",", ""))
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def validate_coordinates(latitude: Any, longitude: Any) -> tuple[float, float] | None:
    """Return (lat, lng) only for a complete, finite, in-range pair; else None."""
    lat = _to_float(latitude)
    lng = _to_float(longitude)
    if lat is None or lng is None:
        return None  # incomplete pair
    if not (LATITUDE_MIN <= lat <= LATITUDE_MAX and LONGITUDE_MIN <= lng <= LONGITUDE_MAX):
        return None  # out of range
    return lat, lng


def coordinate_status(latitude: Any, longitude: Any) -> str:
    """mapped when valid pair; invalid when a pair was supplied but invalid; else unavailable."""
    has_lat = latitude is not None and str(latitude).strip() != ""
    has_lng = longitude is not None and str(longitude).strip() != ""
    if has_lat or has_lng:
        return "mapped" if validate_coordinates(latitude, longitude) else "invalid"
    return "unavailable"


@dataclass(frozen=True)
class LocationEvidence:
    latitude: float | None
    longitude: float | None
    address: str | None
    city: str | None
    state: str | None
    country: str | None
    location_source: str
    location_precision: str
    location_status: str
    original: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "latitude": self.latitude,
            "longitude": self.longitude,
            "address": self.address,
            "city": self.city,
            "state": self.state,
            "country": self.country,
            "location_source": self.location_source,
            "location_precision": self.location_precision,
            "location_status": self.location_status,
            "original": self.original,
        }
