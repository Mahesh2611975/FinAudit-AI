"""Schema-free, evidence-prioritized transaction location enrichment.

No location is invented, no lower-quality evidence overwrites higher-quality
evidence, no merchant registered address is silently treated as transaction
location, and no external geocoding is performed here. This module returns
normalized evidence; it does not create tables, persist provenance or write to
any database.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from .location_confidence import confidence_for_location, location_display_label
from .location_extractor import extract_location
from .location_matcher import LocationMatch, LocationReference, match_reference, reference_coordinates
from .location_validator import LocationEvidence, validate_coordinates

LOCATION_SOURCE_VALUES = frozenset({
    "csv_coordinates", "csv_address", "atm_terminal", "pos_terminal",
    "merchant_reference", "csv_city", "geocoding", "unavailable",
    "stored", "alert", "geocode_cache", "nominatim",
})
LOCATION_PRECISION_VALUES = frozenset({"coordinate", "address", "terminal", "merchant", "city", "unknown"})
LOCATION_STATUS_VALUES = frozenset({
    "mapped", "pending_geocoding", "geocoded", "unavailable", "invalid", "ambiguous",
    "named_only", "address_only", "invalid_coordinates",
})


@dataclass(frozen=True)
class LocationEnrichmentResult:
    """Every normalized location result exposes transparent provenance."""

    latitude: float | None = None
    longitude: float | None = None
    address: str | None = None
    city: str | None = None
    state: str | None = None
    country: str | None = None
    location_original: dict[str, Any] = field(default_factory=dict)
    location_source: str = "unavailable"
    location_precision: str = "unknown"
    source_type: str | None = None
    location_status: str = "unavailable"
    location_confidence: str = "unknown"
    location_evidence: list[dict[str, Any]] = field(default_factory=list)
    location_display_label: str = "Location unavailable"
    review_required: bool = False
    reason: str | None = None
    # In-memory review candidate only; never auto-verified evidence.
    match_candidate: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "latitude": self.latitude,
            "longitude": self.longitude,
            "address": self.address,
            "city": self.city,
            "state": self.state,
            "country": self.country,
            "location_original": self.location_original,
            "location_source": self.location_source,
            "location_precision": self.location_precision,
            "source_type": self.source_type,
            "location_status": self.location_status,
            "location_confidence": self.location_confidence,
            "location_evidence": list(self.location_evidence),
            "location_display_label": self.location_display_label,
            "review_required": self.review_required,
            "reason": self.reason,
            "match_candidate": self.match_candidate,
        }


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _reference_dict(ref: LocationReference | None) -> dict[str, Any] | None:
    if ref is None:
        return None
    return {
        "reference_id": ref.reference_id,
        "merchant_id": ref.merchant_id,
        "terminal_id": ref.terminal_id,
        "merchant_name": ref.merchant_name,
        "reference_source": ref.reference_source,
        "verification_status": ref.verification_status,
        "address": ref.address,
        "city": ref.city,
        "state": ref.state,
        "country": ref.country,
        "latitude": ref.latitude,
        "longitude": ref.longitude,
    }


def _evidence_list(ev: LocationEvidence, source_type: str | None) -> list[dict[str, Any]]:
    evidence: list[dict[str, Any]] = []
    if ev.original:
        evidence.append({"kind": "source_fields", "values": dict(ev.original), "source_type": source_type})
    if ev.latitude is not None and ev.longitude is not None:
        evidence.append({"kind": "explicit_coordinates", "latitude": ev.latitude, "longitude": ev.longitude})
    if ev.address:
        evidence.append({"kind": "explicit_address", "address": ev.address})
    if ev.city or ev.state or ev.country:
        evidence.append({"kind": "explicit_city_state_country", "city": ev.city, "state": ev.state, "country": ev.country})
    return evidence


def _has_explicit_location(ev: LocationEvidence) -> bool:
    return (
        (ev.latitude is not None and ev.longitude is not None)
        or bool(ev.address)
        or bool(ev.city or ev.state or ev.country)
    )


def enrich_location(
    row: dict[str, Any],
    *,
    source_type: str | None = None,
    source_file: str | None = None,
    original_raw: dict[str, Any] | None = None,
    references: Iterable[LocationReference] = (),
) -> LocationEnrichmentResult:
    """Enrich one normalized transaction row without persistence.

    Evidence priority:
    1. explicit valid source coordinates;
    2. explicit transaction address;
    3. ATM/POS terminal location from an authorized verified reference;
    4. verified merchant location from an authorized verified reference;
    5. explicit city/state/country;
    6. optional geocoding is intentionally not invoked here;
    7. unavailable.

    Existing higher-quality evidence is never overwritten by references or
    geocoding. Fuzzy/unverified references are review candidates only.
    """
    ev = extract_location(row, source_kind=source_type)
    original = dict(ev.original)
    if original_raw:
        original.setdefault("original_raw", original_raw)
    if source_file:
        original.setdefault("source_file", source_file)

    match = match_reference(row, references)
    match_candidate = _reference_dict(match.reference) if match.reference is not None else None
    review_required = match.review_required

    # Never lower-quality reference data overwrites explicit transaction evidence.
    if _has_explicit_location(ev):
        return LocationEnrichmentResult(
            latitude=ev.latitude,
            longitude=ev.longitude,
            address=ev.address,
            city=ev.city,
            state=ev.state,
            country=ev.country,
            location_original=original,
            location_source=ev.location_source,
            location_precision=ev.location_precision,
            source_type=source_type,
            location_status=ev.location_status,
            location_confidence=confidence_for_location(
                location_source=ev.location_source,
                location_precision=ev.location_precision,
                location_status=ev.location_status,
                has_valid_coordinates=ev.latitude is not None and ev.longitude is not None,
                has_address=bool(ev.address),
                has_city_level=bool(ev.city or ev.state or ev.country),
            ),
            location_evidence=_evidence_list(ev, source_type),
            location_display_label=location_display_label(
                address=ev.address, city=ev.city, state=ev.state, country=ev.country,
                location_status=ev.location_status,
            ),
            review_required=review_required,
            reason=match.reason if match.reference else None,
            match_candidate=match_candidate,
        )

    # Authorized verified references are lower priority than explicit source
    # evidence. Reference merchant registered address is NOT transaction address
    # unless reference matching is verified; terminal/merchant precision is clear.
    ref = match.reference
    coords = reference_coordinates(ref)
    if match.match_type in {"exact_terminal_id", "exact_merchant_id"} and coords is not None and ref is not None:
        is_terminal = match.match_type == "exact_terminal_id" or bool(ref.terminal_id)
        source = "atm_terminal" if is_terminal else "merchant_reference"
        precision = "terminal" if is_terminal else "merchant"
        return LocationEnrichmentResult(
            latitude=coords[0],
            longitude=coords[1],
            address=ref.address,
            city=ref.city,
            state=ref.state,
            country=ref.country,
            location_original=original,
            location_source=source,
            location_precision=precision,
            source_type=source_type,
            location_status="mapped",
            location_confidence="medium",
            location_evidence=[
                *_evidence_list(ev, source_type),
                {"kind": source, "match_type": match.match_type, "reference": match_candidate},
            ],
            location_display_label=location_display_label(
                address=ref.address, city=ref.city, state=ref.state, country=ref.country,
            ),
            review_required=False,
            reason=match.reason,
            match_candidate=match_candidate,
        )

    # Unavailable source evidence. Invalid pairs are preserved as invalid, not
    # silently treated as missing or fabricated.
    return LocationEnrichmentResult(
        latitude=None,
        longitude=None,
        address=None,
        city=ev.city,
        state=ev.state,
        country=ev.country,
        location_original=original,
        location_source="unavailable",
        location_precision="unknown",
        source_type=source_type,
        location_status=ev.location_status if ev.location_status in {"invalid", "ambiguous"} else "unavailable",
        location_confidence="invalid" if ev.location_status == "invalid" else "unknown",
        location_evidence=_evidence_list(ev, source_type),
        location_display_label=location_display_label(location_status=ev.location_status),
        review_required=review_required,
        reason=match.reason if match.reference else "No reliable location evidence.",
        match_candidate=match_candidate,
    )
