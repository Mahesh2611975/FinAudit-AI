"""Location coverage analytics with no double-counting and no inference."""
from __future__ import annotations

from typing import Any, Iterable

COORDINATE_SOURCES = frozenset({"csv_coordinates", "stored", "alert", "geocoding", "geocode_cache", "nominatim"})
TERMINAL_SOURCES = frozenset({"atm_terminal", "pos_terminal"})
MERCHANT_SOURCES = frozenset({"merchant_reference", "merchant"})
CITY_SOURCES = frozenset({"csv_city", "city", "named_only"})
ADDRESS_SOURCES = frozenset({"csv_address", "address", "address_only"})
INVALID_STATUSES = frozenset({"invalid", "invalid_coordinates"})
AMBIGUOUS_STATUSES = frozenset({"ambiguous"})
PENDING_STATUSES = frozenset({"pending_geocoding", "named_only", "address_only"})


def _get(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _truthy(value: Any) -> bool:
    return value is not None and str(value).strip() != ""


def _has_valid_coordinates(item: Any) -> bool:
    lat = _get(item, "latitude")
    lng = _get(item, "longitude")
    try:
        lat_f = float(lat)
        lng_f = float(lng)
    except (TypeError, ValueError):
        return False
    if lat_f != lat_f or lng_f != lng_f:  # NaN
        return False
    if abs(lat_f) == float("inf") or abs(lng_f) == float("inf"):
        return False
    return -90 <= lat_f <= 90 and -180 <= lng_f <= 180


def _has_address(item: Any) -> bool:
    original = _get(item, "location_original", {}) or {}
    return (
        _truthy(_get(item, "address"))
        or _truthy(original.get("address") if isinstance(original, dict) else None)
        or str(_get(item, "location_status", "") or "").lower() == "address_only"
    )


def _has_city_level(item: Any) -> bool:
    return any(_truthy(_get(item, key)) for key in ("city", "state", "country"))


def location_coverage(items: Iterable[Any]) -> dict[str, Any]:
    """Calculate separate availability and precision metrics.

    Counts are based on one record per transaction; multiple alerts do not
    inflate coverage. Categories are independent diagnostic counts; only
    ``location_coverage_percentage`` uses a mutually exclusive availability
    numerator and cannot double-count a transaction.
    """
    records = list(items)
    total = len(records)

    valid_coordinates = 0
    address_evidence = 0
    terminal_evidence = 0
    merchant_evidence = 0
    city_level = 0
    unavailable = 0
    invalid = 0
    ambiguous = 0
    pending_geocoding = 0
    covered = 0
    coordinate_sources: dict[str, int] = {}
    precision_counts: dict[str, int] = {}
    source_counts: dict[str, int] = {}
    status_counts: dict[str, int] = {}

    for item in records:
        status = str(_get(item, "location_status", "unavailable") or "unavailable").lower()
        source = str(_get(item, "location_source", "unavailable") or "unavailable").lower()
        precision = str(_get(item, "location_precision", "unknown") or "unknown").lower()

        has_coords = _has_valid_coordinates(item)
        has_address = _has_address(item)
        has_city = _has_city_level(item)
        is_terminal = source in TERMINAL_SOURCES or precision == "terminal"
        is_merchant = source in MERCHANT_SOURCES or precision == "merchant"
        is_city = source in CITY_SOURCES or precision == "city" or (not has_coords and has_city)
        is_invalid = status in INVALID_STATUSES
        is_ambiguous = status in AMBIGUOUS_STATUSES
        is_pending = status in PENDING_STATUSES and not has_coords

        if has_coords:
            valid_coordinates += 1
        if has_address or source in ADDRESS_SOURCES:
            address_evidence += 1
        if is_terminal:
            terminal_evidence += 1
        if is_merchant:
            merchant_evidence += 1
        if is_city:
            city_level += 1
        if is_invalid:
            invalid += 1
        if is_ambiguous:
            ambiguous += 1
        if is_pending:
            pending_geocoding += 1

        is_available = has_coords or has_address or is_terminal or is_merchant or is_city
        if not is_available or is_invalid or is_ambiguous:
            unavailable += 1
        else:
            covered += 1

        source_counts[source] = source_counts.get(source, 0) + 1
        precision_counts[precision] = precision_counts.get(precision, 0) + 1
        status_counts[status] = status_counts.get(status, 0) + 1
        if has_coords:
            coordinate_sources[source] = coordinate_sources.get(source, 0) + 1

    def pct(numerator: int) -> float:
        return round((numerator / total) * 100, 2) if total else 0.0

    return {
        "total_eligible_transactions": total,
        "transactions_with_valid_coordinates": valid_coordinates,
        "transactions_with_address_evidence": address_evidence,
        "transactions_with_terminal_evidence": terminal_evidence,
        "transactions_with_merchant_reference_evidence": merchant_evidence,
        "city_level_location_records": city_level,
        "unavailable_location_count": unavailable,
        "invalid_location_count": invalid,
        "ambiguous_location_count": ambiguous,
        "pending_geocoding_count": pending_geocoding,
        # Mutually exclusive availability numerator; no double-counting.
        "transactions_with_location_evidence": covered,
        "location_coverage_percentage": pct(covered),
        # Separate precision metric; not conflated with availability.
        "coordinate_coverage_percentage": pct(valid_coordinates),
        "location_source_counts": dict(sorted(source_counts.items())),
        "location_precision_counts": dict(sorted(precision_counts.items())),
        "location_status_counts": dict(sorted(status_counts.items())),
        "coordinate_source_counts": dict(sorted(coordinate_sources.items())),
        "definitions": {
            "location_coverage_percentage": "One counted available transaction with any reliable evidence divided by total eligible transactions; no double-counting.",
            "coordinate_coverage_percentage": "Transactions with valid coordinates divided by total eligible transactions.",
            "separate_availability_from_precision": True,
            "city_level_is_not_coordinate": True,
            "missing_location_is_not_fraud": True,
        },
    }
