"""Map internal location provenance to existing TransactionRecord fields.

No schema change: existing ``latitude``/``longitude``/``city``/``state``/
``country``/``location_status`` are populated only from real evidence; richer
provenance (source/precision/address/original) is returned in the normalized
schema and preserved raw, not written as new columns. Supplied coordinates are
never overwritten. No FX, no fabricated locations.
"""
from __future__ import annotations

from typing import Any

from .location_validator import LocationEvidence

# Existing app.geo_analytics + risk_engine statuses are a superset; map ours in.
STATUS_TO_MODEL = {
    "mapped": "mapped",
    "geocoded": "geocoded",
    "pending_geocoding": "named_only",   # evidence present, no coordinates yet
    "unavailable": "unavailable",
    "invalid": "invalid_coordinates",
    "ambiguous": "ambiguous",
    "address_only": "address_only",
}


def to_model_fields(evidence: LocationEvidence) -> dict[str, Any]:
    """Return only existing TransactionRecord columns (no new schema)."""
    status = STATUS_TO_MODEL.get(evidence.location_status, evidence.location_status)
    fields: dict[str, Any] = {"location_status": status}
    if evidence.latitude is not None and evidence.longitude is not None:
        fields["latitude"] = evidence.latitude
        fields["longitude"] = evidence.longitude
    if evidence.city:
        fields["city"] = evidence.city[:100]
    if evidence.state:
        fields["state"] = evidence.state[:100]
    if evidence.country:
        fields["country"] = evidence.country[:100]
    return fields


def provenance_summary(evidence: LocationEvidence) -> dict[str, Any]:
    from .location_confidence import confidence_for_location, location_display_label

    has_valid_coordinates = evidence.latitude is not None and evidence.longitude is not None
    location_evidence: list[dict[str, Any]] = []
    if evidence.original:
        location_evidence.append({"kind": "source_fields", "values": dict(evidence.original)})
    if has_valid_coordinates:
        location_evidence.append({
            "kind": "explicit_coordinates",
            "latitude": evidence.latitude,
            "longitude": evidence.longitude,
        })
    if evidence.address:
        location_evidence.append({"kind": "explicit_address", "address": evidence.address})
    if evidence.city or evidence.state or evidence.country:
        location_evidence.append({
            "kind": "explicit_city_state_country",
            "city": evidence.city,
            "state": evidence.state,
            "country": evidence.country,
        })

    return {
        "location_source": evidence.location_source,
        "location_precision": evidence.location_precision,
        "location_status": evidence.location_status,
        "address": evidence.address,
        # Keep both spellings: callers have historically consumed ``original``,
        # while schema-free API/normalized output exposes ``location_original``.
        # This does not imply a new database column.
        "original": evidence.original,
        "location_original": evidence.original,
        "location_confidence": confidence_for_location(
            location_source=evidence.location_source,
            location_precision=evidence.location_precision,
            location_status=evidence.location_status,
            has_valid_coordinates=has_valid_coordinates,
            has_address=bool(evidence.address),
            has_city_level=bool(evidence.city or evidence.state or evidence.country),
        ),
        "location_evidence": location_evidence,
        "location_display_label": location_display_label(
            address=evidence.address,
            city=evidence.city,
            state=evidence.state,
            country=evidence.country,
            location_status=evidence.location_status,
        ),
    }


# --- Ingestion-time reconciliation (no schema change) ----------------------
def reconcile_location_status(
    *,
    has_valid_coordinates: bool,
    has_address: bool,
    has_city_level: bool,
    invalid_pair: bool,
) -> str:
    """Pick existing location_status; never fabricate; address-only separate."""
    if has_valid_coordinates:
        return "mapped"
    if invalid_pair:
        return "invalid_coordinates"
    if has_city_level:
        return "named_only"   # city/state/country only, no validated coordinates
    if has_address:
        return "address_only"  # address evidence, no validated coordinates, no city/state/country
    return "unavailable"


def validated_coordinates(latitude: Any, longitude: Any) -> tuple[float, float] | None:
    """Reuse app.risk_engine._valid_coordinates; never invent or overwrite."""
    try:
        from app.risk_engine import _valid_coordinates  # existing validator
    except Exception:
        from .location_validator import validate_coordinates as _vc
        return _vc(latitude, longitude)
    return _valid_coordinates(latitude, longitude)
