"""Extract location evidence from a normalized transaction row.

Extraction priority (real evidence only):
  1. valid supplied latitude+longitude          -> csv_coordinates / coordinate
  2. full transaction address                   -> csv_address / address
  3. ATM/POS terminal address                   -> atm_terminal|pos_terminal / terminal
  4. verified merchant address                  -> merchant_reference / merchant
  5. city,state,country                         -> csv_city / city
  6. nothing reliable                           -> unavailable / unknown

Supplied coordinates are never overwritten by approximate data. City-level
evidence is never presented as exact coordinates. No location is inferred
from amounts, names, UPI references, transaction IDs, IP, or defaults.
"""
from __future__ import annotations

from typing import Any

from .location_detector import first_value, get_field
from .location_validator import LocationEvidence, validate_coordinates


def _clean(value: str | None) -> str | None:
    text = (value or "").strip()
    return text or None


def extract_location(row: Any, *, source_kind: str | None = None) -> LocationEvidence:
    """Build LocationEvidence from a normalized row without inventing anything."""
    raw_lat = first_value(row, ("latitude", "lat"))
    raw_lng = first_value(row, ("longitude", "lng", "lon", "long"))
    address = _clean(get_field(row, "address"))
    city = _clean(get_field(row, "city"))
    state = _clean(get_field(row, "state"))
    country = _clean(get_field(row, "country"))
    merchant_name = _clean(get_field(row, "merchant_name"))
    atm_id = _clean(get_field(row, "atm_id"))
    terminal_id = _clean(get_field(row, "terminal_id"))
    merchant_id = _clean(get_field(row, "merchant_id"))

    original = {
        "latitude": raw_lat or None,
        "longitude": raw_lng or None,
        "address": address,
        "city": city,
        "state": state,
        "country": country,
        "atm_id": atm_id,
        "terminal_id": terminal_id,
        "merchant_id": merchant_id,
    }

    coords = validate_coordinates(raw_lat, raw_lng)
    has_lat = bool(raw_lat)
    has_lng = bool(raw_lng)
    invalid_pair = (has_lat or has_lng) and coords is None

    # 1. valid supplied coordinates (never overwritten by approximate data)
    if coords is not None:
        return LocationEvidence(
            latitude=coords[0], longitude=coords[1], address=address, city=city,
            state=state, country=country, location_source="csv_coordinates",
            location_precision="coordinate", location_status="mapped", original=original,
        )

    is_atm_pos = source_kind in {"atm_pos", "atm", "pos"} or bool(atm_id or terminal_id)
    # 2/3/4. address evidence; ATM/POS terminal vs merchant vs transaction
    if address:
        if is_atm_pos:
            source = "atm_terminal" if (source_kind in {"atm_pos", "atm"} or atm_id) else "pos_terminal"
            precision = "terminal"
        elif merchant_id and not city and not state:
            source = "merchant_reference"
            precision = "merchant"
        else:
            source = "csv_address"
            precision = "address"
        status = "invalid" if invalid_pair else "pending_geocoding"
        return LocationEvidence(
            latitude=None, longitude=None, address=address, city=city, state=state,
            country=country, location_source=source, location_precision=precision,
            location_status=status, original=original,
        )

    # 5. city/state/country only -> never presented as exact coordinates
    if city or state or country:
        status = "invalid" if invalid_pair else "pending_geocoding"
        return LocationEvidence(
            latitude=None, longitude=None, address=None, city=city, state=state,
            country=country, location_source="csv_city", location_precision="city",
            location_status=status, original=original,
        )

    # terminal identity without address -> keep provenance, no coordinates
    if is_atm_pos and (atm_id or terminal_id):
        return LocationEvidence(
            latitude=None, longitude=None, address=None, city=city, state=state,
            country=country, location_source="atm_terminal" if atm_id else "pos_terminal",
            location_precision="terminal", location_status="unavailable", original=original,
        )

    # merchant name alone is NOT location evidence for the transaction
    # (merchant registered address != physical transaction location); keep it
    # in `original`/merchant but do not infer a location.
    status = "invalid" if invalid_pair else "unavailable"
    return LocationEvidence(
        latitude=None, longitude=None, address=None, city=None, state=None,
        country=None, location_source="unavailable", location_precision="unknown",
        location_status=status, original=original,
    )
