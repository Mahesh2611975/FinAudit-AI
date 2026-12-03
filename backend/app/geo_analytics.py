"""Geographic risk analytics derived from persisted transactions and alerts.

All counts and values below are computed from stored database rows. Stored
coordinates are used first. Named locations are resolved through an optional,
cached geocoder only when coordinates are missing. No analytical value is
hardcoded and no coordinates are fabricated.
"""
from __future__ import annotations

import math
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable

from sqlalchemy.orm import Session

from .errors import UserFacingValueError
from .geocoding import geocoding_enabled, location_key, resolve_locations
from .location.location_confidence import confidence_for_location, location_display_label
from .location.location_coverage import location_coverage
from .models import AuditRun, RiskAlert, TransactionRecord
from .risk_engine import (
    SUPPORTED_CHANNELS,
    _alert_record_ids,
    _alert_transaction_ids,
    _amount,
    _as_date,
    _text,
    _valid_coordinates,
    build_channel_analytics,
    infer_channel_details,
    load_analysis_transactions,
)

SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3, "critical": 4}
HIGH_RISK_LEVELS = {"high", "critical"}
RISK_LEVEL_ORDER = ("low", "medium", "high", "critical")
VALID_RISK_FILTERS = set(RISK_LEVEL_ORDER)
# Risk classification is derived from persisted risk-analysis alerts by
# default. ``imported`` is an explicitly selectable alternative that uses an
# optional CSV-supplied label; it never changes which rows are flagged.
VALID_RISK_SOURCES = ("calculated", "imported")
DEFAULT_RISK_SOURCE = "calculated"
VALID_LOCATION_STATUSES = {
    "mapped", "named_only", "address_only", "invalid_coordinates", "unavailable",
    "pending_geocoding", "geocoded", "invalid", "ambiguous",
}
LOCATION_UNAVAILABLE = "Location unavailable"
VALID_DATASETS = ("non_demo", "demo", "all")
VALID_LOCATION_PRECISIONS = {"coordinate", "address", "terminal", "merchant", "city", "unknown"}
DEMO_SOURCE_MARKERS = (
    "geo-demo", "geographic_transactions_demo", "finaudit_geographic_transactions_demo",
    "geographic transactions demo", "synthetic demo",
)
# `_merge_location_evidence` status vocabulary; `_location_status` normalises
# persisted rows back to existing Geographic Intelligence values.
CHANNEL_ORDER = {channel: index for index, channel in enumerate(SUPPORTED_CHANNELS)}


@dataclass(frozen=True)
class GeoFilterSet:
    start_date: date | None = None
    end_date: date | None = None
    countries: tuple[str, ...] = ()
    cities: tuple[str, ...] = ()
    risk_levels: frozenset[str] = frozenset()
    channels: tuple[str, ...] = ()
    min_amount: float | None = None
    risk_source: str = DEFAULT_RISK_SOURCE
    # Source type is only reliable when persisted; currently unknown is not a
    # match for an explicit source-type filter. No inference from filenames.
    source_type: tuple[str, ...] = ()
    location_precision: tuple[str, ...] = ()
    currency: tuple[str, ...] = ()
    # Demo data is not silently mixed into production geographic analytics.
    dataset: str = "non_demo"

    def as_dict(self) -> dict[str, Any]:
        return {
            "start_date": self.start_date.isoformat() if self.start_date else None,
            "end_date": self.end_date.isoformat() if self.end_date else None,
            "countries": list(self.countries),
            "cities": list(self.cities),
            "risk_levels": sorted(self.risk_levels),
            "channels": list(self.channels),
            "min_amount": self.min_amount,
            "risk_source": self.risk_source,
            "source_type": list(self.source_type),
            "location_precision": list(self.location_precision),
            "currency": list(self.currency),
            "dataset": self.dataset,
        }


def _split_values(value: str | Iterable[str] | None) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items = value.split(",")
    else:
        items = value
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item or "").strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(text)
    return tuple(cleaned)


def parse_geo_filters(
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    country: str | None = None,
    city: str | None = None,
    risk_level: str | None = None,
    channel: str | None = None,
    min_amount: float | str | None = None,
    risk_source: str | None = None,
    source_type: str | Iterable[str] | None = None,
    location_precision: str | Iterable[str] | None = None,
    currency: str | Iterable[str] | None = None,
    dataset: str | None = None,
) -> GeoFilterSet:
    start = _as_date(start_date)
    if start_date and start is None:
        raise UserFacingValueError("start_date must be an ISO date")
    end = _as_date(end_date)
    if end_date and end is None:
        raise UserFacingValueError("end_date must be an ISO date")
    if start and end and start > end:
        raise UserFacingValueError("start_date must be on or before end_date")

    levels = {item.lower() for item in _split_values(risk_level)}
    invalid = levels - VALID_RISK_FILTERS
    if invalid:
        raise UserFacingValueError(
            "risk_level must contain only low, medium, high or critical"
        )

    minimum: float | None = None
    if min_amount not in (None, ""):
        try:
            minimum = float(min_amount)
        except (TypeError, ValueError) as exc:
            raise UserFacingValueError("min_amount must be a number") from exc
        if not math.isfinite(minimum) or minimum < 0:
            raise UserFacingValueError("min_amount must be zero or greater")

    source = str(risk_source or DEFAULT_RISK_SOURCE).lower()
    if source not in VALID_RISK_SOURCES:
        raise UserFacingValueError("risk_source must be 'calculated' or 'imported'")

    precisions = {item.lower() for item in _split_values(location_precision)}
    invalid_precisions = precisions - VALID_LOCATION_PRECISIONS
    if invalid_precisions:
        raise UserFacingValueError(
            "location_precision must contain only coordinate, address, terminal, merchant, city or unknown"
        )

    dataset_value = str(dataset or "non_demo").strip().lower()
    if dataset_value not in VALID_DATASETS:
        raise UserFacingValueError("dataset must be 'non_demo', 'demo' or 'all'")

    return GeoFilterSet(
        start_date=start,
        end_date=end,
        countries=_split_values(country),
        cities=_split_values(city),
        risk_levels=frozenset(levels),
        channels=_split_values(channel),
        min_amount=minimum,
        risk_source=source,
        source_type=_split_values(source_type),
        location_precision=_split_values(location_precision),
        currency=_split_values(currency),
        dataset=dataset_value,
    )


def _alert_indexes(
    alerts: Iterable[RiskAlert],
) -> tuple[dict[int, list[RiskAlert]], dict[str, list[RiskAlert]]]:
    by_record: dict[int, list[RiskAlert]] = defaultdict(list)
    by_transaction: dict[str, list[RiskAlert]] = defaultdict(list)
    for alert in alerts:
        for record_id in _alert_record_ids(alert):
            by_record[record_id].append(alert)
        for transaction_id in _alert_transaction_ids(alert):
            by_transaction[transaction_id].append(alert)
    return by_record, by_transaction


def _related_alerts(
    record: TransactionRecord,
    by_record: dict[int, list[RiskAlert]],
    by_transaction: dict[str, list[RiskAlert]],
) -> list[RiskAlert]:
    related = list(by_record.get(record.id, []))
    transaction_id = _text(record.transaction_id)
    if transaction_id:
        related.extend(by_transaction.get(transaction_id, []))
    unique = {alert.id: alert for alert in related if alert.id is not None}
    return sorted(
        unique.values(),
        key=lambda alert: (SEVERITY_RANK.get(alert.severity, 0), alert.risk_score),
        reverse=True,
    )


def _risk_from_alerts(alerts: list[RiskAlert]) -> tuple[str, int, bool, str]:
    if not alerts:
        return (
            "low",
            0,
            False,
            "No anomaly alert is linked to this transaction in the latest analysis.",
        )
    strongest = max(
        alerts,
        key=lambda alert: (SEVERITY_RANK.get(alert.severity, 0), alert.risk_score),
    )
    level = strongest.severity if strongest.severity in SEVERITY_RANK else "low"
    score = max(int(alert.risk_score or 0) for alert in alerts)
    reasons: list[str] = []
    for alert in alerts:
        text = _text(alert.explanation)
        if text and text not in reasons:
            reasons.append(text)
        if len(reasons) >= 3:
            break
    return level, score, True, " · ".join(reasons)[:900]


def _imported_level(record: TransactionRecord) -> str | None:
    """Return a normalised CSV-supplied risk label, never a calculated score."""
    value = _text(getattr(record, "imported_risk_level", None)).lower()
    return value if value in VALID_RISK_FILTERS else None


def _select_risk_level(
    calculated: str, imported: str | None, source: str
) -> tuple[str, bool]:
    """Pick the classification level for the selected source.

    ``flagged`` is always derived from linked alerts (see ``_risk_from_alerts``)
    and is never derived from an imported label, so an imported label can never
    be presented as proof of fraud.
    """
    if source == "imported" and imported:
        return imported, True
    return calculated, False


def _flagged_value(entry: dict[str, Any]) -> float:
    """Single source of truth for the value of one flagged transaction.

    One entry represents one stored transaction, and ``amount`` is that
    transaction's own absolute amount. Multiple alerts linked to the same
    transaction are de-duplicated in ``_related_alerts`` before this value is
    used, so a transaction is counted at most once in any aggregate.
    """
    return entry["amount"] if entry.get("flagged") else 0.0


def _currency_for(record: TransactionRecord, alerts: list[RiskAlert]) -> str:
    for alert in alerts:
        code = _text(alert.currency).upper()
        if len(code) == 3 and code.isalpha():
            return code
    code = _text(getattr(record, "currency", None)).upper()
    if len(code) == 3 and code.isalpha():
        return code
    return "UNKNOWN"


def _merge_location(
    record: TransactionRecord, alerts: list[RiskAlert]
) -> tuple[str, str, str, tuple[float, float] | None, str]:
    country = _text(record.country)
    state = _text(record.state)
    city = _text(record.city)
    coords = _valid_coordinates(record.latitude, record.longitude)
    source = "stored" if coords else ""

    if not (country and state and city) or coords is None:
        for alert in alerts:
            if not country:
                country = _text(alert.country)
            if not state:
                state = _text(alert.state)
            if not city:
                city = _text(alert.city)
            if coords is None:
                alert_coords = _valid_coordinates(alert.latitude, alert.longitude)
                if alert_coords:
                    coords = alert_coords
                    source = "alert"

    return country, state, city, coords, source


def _location_status(record: TransactionRecord) -> str:
    stored = _text(getattr(record, "location_status", None)).lower()
    has_coords = _valid_coordinates(record.latitude, record.longitude) is not None
    has_city_level = any(_text(getattr(record, key, None)) for key in ("city", "state", "country"))

    if stored in {"invalid", "invalid_coordinates"}:
        return "invalid_coordinates"
    if stored == "ambiguous":
        return "ambiguous"
    if stored == "address_only":
        return "address_only"
    if stored == "pending_geocoding":
        return "pending_geocoding" if has_city_level else "unavailable"
    if stored == "named_only":
        return "named_only" if has_city_level else "unavailable"
    if has_coords:
        return "mapped"
    if stored == "unavailable":
        return "unavailable"
    if stored in VALID_LOCATION_STATUSES and stored not in {"mapped", "geocoded"}:
        return stored
    if has_city_level:
        return "named_only"
    return "unavailable"


def _matches_channel(entry_channel: str, channels: tuple[str, ...]) -> bool:
    if not channels:
        return True
    wanted = {item.lower() for item in channels}
    return entry_channel.lower() in wanted


def _matches_value(actual: Any, requested: tuple[str, ...]) -> bool:
    if not requested:
        return True
    wanted = {item.lower() for item in requested}
    return str(actual or "").strip().lower() in wanted


def _matches_currency(actual: Any, requested: tuple[str, ...]) -> bool:
    if not requested:
        return True
    wanted = {item.lower() for item in requested}
    return str(actual or "").strip().lower() in wanted


def _matches_risk(actual: str, requested: frozenset[str]) -> bool:
    if not requested:
        return True
    if actual in requested:
        return True
    # The dashboard groups critical findings under the red "high" filter.
    return "high" in requested and actual == "critical"


def _in_date_range(value: Any, filters: GeoFilterSet) -> bool:
    if not filters.start_date and not filters.end_date:
        return True
    parsed = _as_date(value)
    if parsed is None:
        return False
    if filters.start_date and parsed < filters.start_date:
        return False
    if filters.end_date and parsed > filters.end_date:
        return False
    return True


def _is_demo_transaction(
    record: TransactionRecord,
    runs_by_id: dict[int, AuditRun],
    demo_run_ids: set[int],
) -> bool:
    """Detect demo data from batch/source metadata, not only an ID prefix.

    Current schema has no dedicated demo flag. We use persisted `source_file`
    plus `AuditRun.filename`/`source_files`. A transaction_id prefix alone is
    not sufficient; no new persistent filtering rule is invented.
    """
    if record.audit_run_id is not None and record.audit_run_id in demo_run_ids:
        return True
    run = runs_by_id.get(record.audit_run_id) if record.audit_run_id is not None else None
    names = [
        _text(record.source_file),
        _text(getattr(run, "filename", None)) if run else None,
        _text(getattr(run, "source_files", None)) if run else None,
    ]
    haystack = " ".join(name for name in names if name).lower()
    return any(marker in haystack for marker in DEMO_SOURCE_MARKERS)


def _source_type(record: TransactionRecord) -> str:
    # `TransactionRecord.source_type` is not a current column. Do not infer
    # PhonePe/GooglePay/Paytm/ATM-POS from filenames or descriptions.
    value = _text(getattr(record, "source_type", None))
    return value.lower() if value else "unknown"


def _location_original(record: TransactionRecord, country: str | None, state: str | None, city: str | None) -> dict[str, Any]:
    # Only persisted fields; raw original location JSON is not in current schema.
    return {
        "latitude": record.latitude,
        "longitude": record.longitude,
        "city": city,
        "state": state,
        "country": country,
        "source_file": record.source_file,
        "source_row": record.source_row,
    }


def _location_precision(location_status: str, has_coordinates: bool, has_address: bool, has_city_level: bool) -> str:
    if has_coordinates:
        return "coordinate"
    if has_address or location_status == "address_only":
        return "address"
    if location_status in {"named_only", "pending_geocoding", "city"} or has_city_level:
        return "city"
    return "unknown"


def _location_available(entry: dict[str, Any]) -> bool:
    """Reconcile with ``location_coverage`` availability; no double-counting.

    Delegates to the authoritative ``location_coverage`` calculation so the KPI
    "Location Unavailable" count, investigation signal, and coverage panel all
    agree. Invalid/ambiguous/unavailable and no-evidence records are not
    available; missing location is not fraud.
    """
    return location_coverage([entry])["unavailable_location_count"] == 0


def _investigation_signal(entry: dict[str, Any]) -> str:
    """Explainable geographic investigation signal; missing location != fraud."""
    status = str(entry.get("location_status") or "unavailable").lower()
    if status in {"invalid_coordinates", "invalid"}:
        return "invalid_location_evidence_review"
    if status == "ambiguous":
        return "ambiguous_location_review"
    if not _location_available(entry):
        return "missing_location_data_quality_review"
    precision = str(entry.get("location_precision") or "unknown").lower()
    verified_precision = precision in {"coordinate", "terminal", "merchant"}
    if entry.get("flagged") and entry.get("risk_level") in HIGH_RISK_LEVELS and verified_precision:
        return "high_risk_located_transaction_review"
    if entry.get("linked_alert_count", 0) >= 2 and verified_precision:
        return "repeated_alerts_at_verified_location_review"
    if entry.get("flagged"):
        return "risk_alert_with_location_context_review"
    if not verified_precision:
        return "location_precision_review"
    return "no_geographic_risk_signal"


def _base_entries(
    db: Session, filters: GeoFilterSet
) -> tuple[list[dict[str, Any]], dict[str, Any], list[TransactionRecord]]:
    snapshot_records = load_analysis_transactions(db)
    records = list(snapshot_records)
    alerts = db.query(RiskAlert).all()
    by_record, by_transaction = _alert_indexes(alerts)
    runs = {run.id: run for run in db.query(AuditRun).all()}
    demo_run_ids = {
        run.id
        for run in runs.values()
        if any(
            marker in " ".join(filter(None, [run.filename or "", run.source_files or ""])).lower()
            for marker in DEMO_SOURCE_MARKERS
        )
    }

    entries: list[dict[str, Any]] = []
    for record in records:
        amount = abs(_amount(record.amount))
        channel, channel_source = infer_channel_details(record)
        related = _related_alerts(record, by_record, by_transaction)
        calculated_level, risk_score, flagged, reason = _risk_from_alerts(related)
        imported_level = _imported_level(record)
        risk_level, risk_is_imported = _select_risk_level(
            calculated_level, imported_level, filters.risk_source
        )
        country, state, city, coords, location_source = _merge_location(
            record, related
        )

        is_demo = _is_demo_transaction(record, runs, demo_run_ids)
        dataset = "demo" if is_demo else "non_demo"
        if filters.dataset == "non_demo" and is_demo:
            continue
        if filters.dataset == "demo" and not is_demo:
            continue

        if filters.countries and _text(country).lower() not in {
            item.lower() for item in filters.countries
        }:
            continue
        if filters.cities and _text(city).lower() not in {
            item.lower() for item in filters.cities
        }:
            continue
        if filters.min_amount is not None and amount < filters.min_amount:
            continue
        if not _matches_channel(channel, filters.channels):
            continue
        if not _matches_risk(risk_level, filters.risk_levels):
            continue
        if not _in_date_range(record.date, filters):
            continue

        source_type = _source_type(record)
        location_status = "mapped" if coords else _location_status(record)
        has_city_level = bool(city or state or country)
        has_address = location_status == "address_only"
        location_precision = _location_precision(
            location_status,
            has_coordinates=coords is not None,
            has_address=has_address,
            has_city_level=has_city_level,
        )

        if not _matches_value(source_type, filters.source_type):
            continue
        if not _matches_value(location_precision, filters.location_precision):
            continue
        if not _matches_currency(_currency_for(record, related), filters.currency):
            continue

        entries.append(
            {
                "record": record,
                "amount": amount,
                "currency": _currency_for(record, related),
                "channel": channel,
                "channel_source": channel_source,
                "merchant": _text(getattr(record, "merchant", None)) or None,
                "alerts": related,
                "alert_ids": sorted(
                    alert.alert_code for alert in related if alert.alert_code
                ),
                "linked_alert_count": len(related),
                "risk_level": risk_level,
                "risk_score": risk_score,
                "calculated_risk_level": calculated_level,
                "imported_risk_level": imported_level,
                "risk_is_imported": risk_is_imported,
                "flagged": flagged,
                "reason": reason,
                "country": country or None,
                "state": state or None,
                "city": city or None,
                "latitude": coords[0] if coords else None,
                "longitude": coords[1] if coords else None,
                "location_source": location_source or "unavailable",
                "location_status": location_status,
                "location_precision": location_precision,
                "location_original": _location_original(record, country or None, state or None, city or None),
                "source_type": source_type,
                "location_confidence": confidence_for_location(
                    location_source=location_source,
                    location_precision=location_precision,
                    location_status=location_status,
                    has_valid_coordinates=coords is not None,
                    has_address=has_address,
                    has_city_level=has_city_level,
                ),
                "location_evidence": (
                    (
                        [{"kind": "explicit_coordinates", "latitude": coords[0], "longitude": coords[1], "source": location_source}]
                        if coords else []
                    )
                    + (
                        [{"kind": "explicit_city_state_country", "city": city or None, "state": state or None, "country": country or None}]
                        if has_city_level else []
                    )
                    + ([{"kind": "source_file", "source_file": record.source_file, "source_row": record.source_row}] if record.source_file else [])
                ),
                "location_display_label": _display_name({
                    "city": city or None, "state": state or None, "country": country or None,
                }),
                "source_file": record.source_file,
                "source_row": record.source_row,
                "is_demo": is_demo,
                "dataset": dataset,
            }
        )
        entries[-1]["investigation_signal"] = _investigation_signal(entries[-1])

    options = _filter_options(records)
    return entries, options, records


def _filter_options(records: Iterable[TransactionRecord]) -> dict[str, Any]:
    records = list(records)
    observed = {infer_channel_details(record)[0] for record in records}
    # Keep Unknown available even when no transaction currently uses it so a
    # user can filter explicitly for records with an unavailable channel.
    observed.add("Unknown")
    channels = sorted(
        observed,
        key=lambda channel: (CHANNEL_ORDER.get(channel, len(CHANNEL_ORDER)), channel),
    )
    return {
        "countries": sorted(
            {_text(record.country) for record in records if _text(record.country)},
            key=str.lower,
        ),
        "states": sorted(
            {_text(record.state) for record in records if _text(record.state)},
            key=str.lower,
        ),
        "cities": sorted(
            {_text(record.city) for record in records if _text(record.city)},
            key=str.lower,
        ),
        "channels": channels,
        "risk_levels": list(RISK_LEVEL_ORDER),
        "risk_sources": list(VALID_RISK_SOURCES),
        "source_types": sorted({_source_type(record) for record in records} | {"unknown"}),
        "location_precisions": sorted(
            {
                _location_precision(
                    _location_status(record),
                    has_coordinates=_valid_coordinates(record.latitude, record.longitude) is not None,
                    has_address=_location_status(record) == "address_only",
                    has_city_level=bool(_text(record.city) or _text(record.state) or _text(record.country)),
                )
                for record in records
            }
        ),
        "currencies": sorted(
            {(_text(record.currency) or "UNKNOWN").upper() for record in records}
        ),
        "datasets": list(VALID_DATASETS),
    }


def _resolve_missing_coordinates(
    db: Session,
    entries: list[dict[str, Any]],
    *,
    allow_geocode: bool,
) -> dict[str, Any]:
    named = [
        entry
        for entry in entries
        if entry["latitude"] is None
        and any(entry.get(key) for key in ("city", "state", "country"))
    ]
    if not named:
        return {
            "enabled": geocoding_enabled(),
            "provider": "nominatim" if geocoding_enabled() else None,
            "requested": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "network_lookups": 0,
            "unresolved": 0,
            "errors": 0,
        }

    resolved, stats = resolve_locations(
        db,
        [
            {
                "city": entry.get("city"),
                "state": entry.get("state"),
                "country": entry.get("country"),
            }
            for entry in named
        ],
        allow_network=allow_geocode and geocoding_enabled(),
        # This task forbids persistent DB changes. Geocoding may read an
        # existing cache in a disposable/test DB, but must not add/update rows.
        persist_cache=False,
    )

    for entry in named:
        key = location_key(entry.get("city"), entry.get("state"), entry.get("country"))
        result = resolved.get(key)
        if not result:
            continue
        entry["latitude"] = result["latitude"]
        entry["longitude"] = result["longitude"]
        entry["location_source"] = result["source"]
        # Geocoded city/address evidence is address-derived, not exact GPS.
        entry["location_status"] = "geocoded"
        entry["location_precision"] = "coordinate"
        entry["location_confidence"] = "medium"
        entry["investigation_signal"] = _investigation_signal(entry)
    return stats


def _display_name(entry: dict[str, Any]) -> str:
    parts = [
        _text(entry.get("city")),
        _text(entry.get("state")),
        _text(entry.get("country")),
    ]
    label = ", ".join(part for part in parts if part)
    return label or LOCATION_UNAVAILABLE


def _marker(entry: dict[str, Any]) -> dict[str, Any]:
    record: TransactionRecord = entry["record"]
    return {
        "id": record.id,
        "transaction_id": record.transaction_id or f"Record {record.id}",
        "date": record.date,
        "amount": round(entry["amount"], 2),
        "currency": entry["currency"],
        "risk_score": entry["risk_score"],
        "risk_level": entry["risk_level"],
        "risk_classification_source": (
            "imported" if entry.get("risk_is_imported") else "calculated"
        ),
        "calculated_risk_level": entry.get("calculated_risk_level"),
        "imported_risk_level": entry.get("imported_risk_level"),
        "marker_group": (
            "high"
            if entry["risk_level"] in HIGH_RISK_LEVELS
            else "medium"
            if entry["risk_level"] == "medium"
            else "low"
        ),
        "flagged": entry["flagged"],
        "reason": entry["reason"],
        "city": entry["city"],
        "state": entry["state"],
        "country": entry["country"],
        "latitude": entry["latitude"],
        "longitude": entry["longitude"],
        "source_file": record.source_file,
        "source_row": record.source_row,
        "channel": entry["channel"],
        "channel_source": entry["channel_source"],
        "channel_original": _text(getattr(record, "channel_original", None)) or None,
        "linked_alert_count": entry.get("linked_alert_count") if entry.get("linked_alert_count") is not None else len(entry.get("alerts", [])),
        "merchant": entry["merchant"],
        "vendor": record.vendor,
        "description": record.description,
        "location_status": entry["location_status"],
        "location_source": entry["location_source"],
        "location_precision": entry.get("location_precision", "unknown"),
        "location_original": entry.get("location_original", {}),
        "source_type": entry.get("source_type", "unknown"),
        "location_confidence": entry.get("location_confidence", "unknown"),
        "location_evidence": entry.get("location_evidence", []),
        "location_display_label": entry.get("location_display_label") or _display_name(entry),
        "address": entry.get("address"),
        "is_demo": bool(entry.get("is_demo")),
        "dataset": entry.get("dataset", "non_demo"),
        "investigation_signal": entry.get("investigation_signal", "no_geographic_risk_signal"),
        "alert_ids": entry["alert_ids"],
        "location_label": _display_name(entry),
    }


def _investigation_row(entry: dict[str, Any]) -> dict[str, Any]:
    marker = _marker(entry)
    return {
        "id": marker["id"],
        "transaction_id": marker["transaction_id"],
        "transaction_date": marker["date"],
        "amount": marker["amount"],
        "currency": marker["currency"],
        "merchant": marker["merchant"] or marker["vendor"],
        "location": marker["location_display_label"] or marker["location_label"],
        "location_source": marker["location_source"],
        "location_precision": marker["location_precision"],
        "location_status": marker["location_status"],
        "existing_risk_level": marker["risk_level"],
        "risk_score": marker["risk_score"],
        "investigation_signal": marker["investigation_signal"],
        "alert_ids": marker["alert_ids"],
        "source_file": marker["source_file"],
        "source_row": marker["source_row"],
        "source_type": marker["source_type"],
        "is_demo": marker["is_demo"],
        "dataset": marker["dataset"],
        "location_original": marker["location_original"],
        "location_evidence": marker["location_evidence"],
    }


def _location_key(entry: dict[str, Any]) -> str:
    if entry.get("latitude") is not None and entry.get("longitude") is not None:
        return f"coord:{round(float(entry['latitude']), 5)}:{round(float(entry['longitude']), 5)}"
    parts = [
        str(entry.get("city") or "").strip().lower(),
        str(entry.get("state") or "").strip().lower(),
        str(entry.get("country") or "").strip().lower(),
    ]
    label = "|".join(p for p in parts if p)
    return f"named:{label}" if label else ""


def _missing_location_reason(entry: dict[str, Any]) -> str:
    status = str(entry.get("location_status") or "unavailable").lower()
    if status in {"invalid", "invalid_coordinates"}:
        return "Invalid coordinates supplied; invalid pair is ignored and not plotted."
    if status == "ambiguous":
        return "Ambiguous location evidence; manual review required."
    if status == "address_only":
        return "Address evidence exists but no validated coordinates; optional geocoding is disabled or did not resolve it."
    if status in {"named_only", "pending_geocoding"}:
        return "City/state/country evidence exists but no validated transaction coordinates."
    if status == "unavailable":
        # Cannot distinguish absent source columns from no persisted evidence in current schema.
        return "No reliable location evidence is persisted; source CSV location fields may be absent or no verified reference matched."
    return "No usable coordinates; location remains unavailable."


def missing_location_analysis(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Transactions without usable coordinates; missing location is not fraud."""
    rows: list[dict[str, Any]] = []
    for entry in entries:
        if entry.get("latitude") is not None and entry.get("longitude") is not None:
            continue
        row = _investigation_row(entry)
        row["unavailable_reason"] = _missing_location_reason(entry)
        row["data_quality_review"] = True
        row["not_fraud_indicator"] = True
        rows.append(row)
    return rows


def geographic_risk_signals(
    entries: list[dict[str, Any]],
    unusual_locations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Explainable signals; never infer fraud from missing location."""
    by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entry in entries:
        key = _location_key(entry)
        if key:
            by_key[key].append(entry)

    repeated_high_risk: list[dict[str, Any]] = []
    repeated_terminal: list[dict[str, Any]] = []
    repeated_merchant: list[dict[str, Any]] = []
    for key, group in by_key.items():
        if len(group) < 2:
            continue
        high = [e for e in group if e.get("risk_level") in HIGH_RISK_LEVELS]
        if len(high) >= 2:
            repeated_high_risk.append({
                "location_key": key,
                "location": _display_name(group[0]),
                "transaction_count": len(group),
                "high_risk_count": len(high),
                "transaction_ids": sorted(str(e.get("transaction_id") or e["record"].transaction_id or e["record"].id) for e in group),
                "alert_ids": sorted({a for e in group for a in e.get("alert_ids", [])}),
                "precision": group[0].get("location_precision", "unknown"),
                "reason": "Repeated high-risk transactions at the same verified location key; human review required, not fraud conviction.",
            })
        if any(e.get("location_precision") == "terminal" for e in group):
            repeated_terminal.append({
                "location_key": key,
                "transaction_count": len(group),
                "high_risk_count": len(high),
                "transaction_ids": sorted(str(e.get("transaction_id") or e["record"].transaction_id or e["record"].id) for e in group),
                "reason": "Repeated transactions associated with the same terminal/location key; verify terminal reference before investigation.",
            })
        if any(e.get("location_precision") == "merchant" for e in group):
            repeated_merchant.append({
                "location_key": key,
                "transaction_count": len(group),
                "high_risk_count": len(high),
                "transaction_ids": sorted(str(e.get("transaction_id") or e["record"].transaction_id or e["record"].id) for e in group),
                "reason": "Repeated alerts associated with a verified merchant location; verify merchant reference before investigation.",
            })

    return {
        "repeated_high_risk_at_location": sorted(repeated_high_risk, key=lambda x: (x["high_risk_count"], x["transaction_count"]), reverse=True),
        "repeated_terminal_related_alerts": sorted(repeated_terminal, key=lambda x: x["transaction_count"], reverse=True),
        "repeated_merchant_alert_concentrations": sorted(repeated_merchant, key=lambda x: x["transaction_count"], reverse=True),
        "unusual_geographic_concentration": list(unusual_locations or []),
        "missing_location_data_quality": {
            "count": sum(1 for e in entries if not _location_available(e)),
            "not_fraud_indicator": True,
            "reason": "Missing location is a data-quality signal, not suspicious activity.",
        },
        "location_coverage_change": {
            "available": False,
            "reason": "No historical location-coverage snapshots are persisted in current schema; no change score is fabricated.",
        },
        "note": "Signals are explainable leads for human review; they do not overwrite risk scores or create risk alerts.",
    }


def location_investigation(
    entries: list[dict[str, Any]],
    *,
    page: int = 1,
    page_size: int = 50,
    filter_signal: str | None = None,
) -> dict[str, Any]:
    rows = [_investigation_row(e) for e in entries]
    if filter_signal:
        rows = [r for r in rows if r["investigation_signal"] == filter_signal]
    page = max(1, page)
    page_size = max(1, min(page_size, 200))
    total = len(rows)
    start = (page - 1) * page_size
    return {
        "items": rows[start:start + page_size],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size if total else 0,
    }


def _country_aggregates(
    entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    for entry in entries:
        country = _text(entry.get("country"))
        if not country or entry["latitude"] is None:
            continue
        key = country.lower()
        bucket = buckets.setdefault(
            key,
            {
                "country": country,
                "transaction_count": 0,
                "total_value": 0.0,
                "critical_count": 0,
                "high_count": 0,
                "medium_count": 0,
                "low_count": 0,
                "flagged_count": 0,
                "flagged_value": 0.0,
                "risk_score_total": 0,
                "max_risk_score": 0,
                "_cities": set(),
                "_latitudes": [],
                "_longitudes": [],
            },
        )
        bucket["transaction_count"] += 1
        bucket["total_value"] += entry["amount"]
        bucket[f"{entry['risk_level']}_count"] += 1
        bucket["risk_score_total"] += entry["risk_score"]
        bucket["max_risk_score"] = max(
            bucket["max_risk_score"], entry["risk_score"]
        )
        if entry["flagged"]:
            bucket["flagged_count"] += 1
            bucket["flagged_value"] += _flagged_value(entry)
        if entry.get("city"):
            bucket["_cities"].add(_text(entry["city"]).lower())
        bucket["_latitudes"].append(entry["latitude"])
        bucket["_longitudes"].append(entry["longitude"])

    result: list[dict[str, Any]] = []
    for bucket in buckets.values():
        count = bucket["transaction_count"]
        high_risk_count = bucket["high_count"] + bucket["critical_count"]
        result.append(
            {
                "country": bucket["country"],
                "transaction_count": count,
                "total_value": round(bucket["total_value"], 2),
                "critical_count": bucket["critical_count"],
                "high_count": bucket["high_count"],
                "medium_count": bucket["medium_count"],
                "low_count": bucket["low_count"],
                "high_risk_count": high_risk_count,
                "flagged_count": bucket["flagged_count"],
                "flagged_value": round(bucket["flagged_value"], 2),
                "average_risk_score": round(bucket["risk_score_total"] / count, 1)
                if count
                else 0,
                "max_risk_score": bucket["max_risk_score"],
                "city_count": len(bucket["_cities"]),
                "latitude": round(
                    statistics.fmean(bucket["_latitudes"]), 5
                )
                if bucket["_latitudes"]
                else None,
                "longitude": round(
                    statistics.fmean(bucket["_longitudes"]), 5
                )
                if bucket["_longitudes"]
                else None,
            }
        )
    result.sort(
        key=lambda item: (
            item["high_risk_count"],
            item["flagged_value"],
            item["transaction_count"],
        ),
        reverse=True,
    )
    return result


def _city_aggregates(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[tuple[str, str, str], dict[str, Any]] = {}
    for entry in entries:
        city = _text(entry.get("city"))
        if not city or entry["latitude"] is None:
            continue
        key = (
            city.lower(),
            _text(entry.get("state")).lower(),
            _text(entry.get("country")).lower(),
        )
        bucket = buckets.setdefault(
            key,
            {
                "city": city,
                "state": entry.get("state"),
                "country": entry.get("country"),
                "latitude": entry["latitude"],
                "longitude": entry["longitude"],
                "transaction_count": 0,
                "total_value": 0.0,
                "critical_count": 0,
                "high_count": 0,
                "medium_count": 0,
                "low_count": 0,
                "flagged_count": 0,
                "flagged_value": 0.0,
                "risk_score_total": 0,
                "max_risk_score": 0,
            },
        )
        bucket["transaction_count"] += 1
        bucket["total_value"] += entry["amount"]
        bucket[f"{entry['risk_level']}_count"] += 1
        bucket["risk_score_total"] += entry["risk_score"]
        bucket["max_risk_score"] = max(bucket["max_risk_score"], entry["risk_score"])
        if entry["flagged"]:
            bucket["flagged_count"] += 1
            bucket["flagged_value"] += _flagged_value(entry)

    result: list[dict[str, Any]] = []
    for bucket in buckets.values():
        count = bucket["transaction_count"]
        high_risk_count = bucket["high_count"] + bucket["critical_count"]
        result.append(
            {
                "city": bucket["city"],
                "state": bucket["state"],
                "country": bucket["country"],
                "latitude": bucket["latitude"],
                "longitude": bucket["longitude"],
                "transaction_count": count,
                "total_value": round(bucket["total_value"], 2),
                "critical_count": bucket["critical_count"],
                "high_count": bucket["high_count"],
                "medium_count": bucket["medium_count"],
                "low_count": bucket["low_count"],
                "high_risk_count": high_risk_count,
                "flagged_count": bucket["flagged_count"],
                "flagged_value": round(bucket["flagged_value"], 2),
                "average_risk_score": round(bucket["risk_score_total"] / count, 1)
                if count
                else 0,
                "max_risk_score": bucket["max_risk_score"],
            }
        )
    result.sort(
        key=lambda item: (
            item["high_risk_count"],
            item["flagged_value"],
            item["transaction_count"],
        ),
        reverse=True,
    )
    return result


def _unusual_locations(
    cities: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    counts = [item["transaction_count"] for item in cities]
    if len(counts) < 2:
        return []
    mean = statistics.fmean(counts)
    deviation = statistics.pstdev(counts)
    threshold = mean + (2 * deviation) if deviation > 0 else max(2.0, mean)
    threshold = max(threshold, 2.0)
    unusual = []
    for item in cities:
        if item["transaction_count"] < threshold:
            continue
        unusual.append(
            {
                **item,
                "activity_threshold": round(threshold, 2),
                "activity_index": round(item["transaction_count"] / mean, 2)
                if mean
                else 0,
            }
        )
    unusual.sort(key=lambda item: item["transaction_count"], reverse=True)
    return unusual


def _trend(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if entry["latitude"] is None:
            continue
        day = _text(entry["record"].date)[:10]
        if not day:
            continue
        bucket = buckets.setdefault(
            day,
            {
                "date": day,
                "total": 0,
                "critical": 0,
                "high": 0,
                "medium": 0,
                "low": 0,
                "flagged": 0,
                "flagged_value": 0.0,
            },
        )
        bucket["total"] += 1
        bucket[entry["risk_level"]] += 1
        if entry["flagged"]:
            bucket["flagged"] += 1
            bucket["flagged_value"] += _flagged_value(entry)
    series = []
    for day in sorted(buckets):
        item = buckets[day]
        series.append({**item, "flagged_value": round(item["flagged_value"], 2)})
    return series


def _summary(
    entries: list[dict[str, Any]],
    geocoding_stats: dict[str, Any],
    total_records: int,
    risk_source: str = DEFAULT_RISK_SOURCE,
) -> dict[str, Any]:
    located = [
        entry for entry in entries
        if entry.get("latitude") is not None
        and entry.get("longitude") is not None
    ]
    named = [
        entry
        for entry in entries
        if entry.get("city") or entry.get("state") or entry.get("country")
    ]
    coordinate_backed = [
        entry
        for entry in located
        if entry["location_source"] in {"stored", "alert"}
    ]
    geocoded = [
        entry
        for entry in located
        if entry["location_source"] in {"geocode_cache", "nominatim"}
    ]
    flagged = [entry for entry in located if entry["flagged"]]
    high_risk = [
        entry for entry in located if entry["risk_level"] in HIGH_RISK_LEVELS
    ]
    # Distribution over every matched transaction so the four levels always add
    # up to ``total_transactions_matched`` for the selected classification source.
    distribution = Counter(entry["risk_level"] for entry in entries)
    mapped_distribution = Counter(entry["risk_level"] for entry in located)
    status_counts = Counter(entry.get("location_status", "unavailable") for entry in entries)
    countries = {_text(entry.get("country")).lower() for entry in located if entry.get("country")}
    cities = {
        (
            _text(entry.get("city")).lower(),
            _text(entry.get("state")).lower(),
            _text(entry.get("country")).lower(),
        )
        for entry in located
        if entry.get("city")
    }
    linked = [entry for entry in entries if entry.get("linked_alert_count", 0) > 0]
    imported_labels = [
        entry for entry in entries if entry.get("imported_risk_level")
    ]
    return {
        "total_transactions": len(entries),
        "total_transactions_matched": len(entries),
        "total_transactions_in_snapshot": total_records,
        "transactions_with_coordinates": len(located),
        "transactions_without_coordinates": len(entries) - len(located),
        "transactions_with_linked_alerts": len(linked),
        "transactions_without_linked_alerts": len(entries) - len(linked),
        "classification_source": risk_source,
        "imported_label_transactions": len(imported_labels),
        "transactions_with_location_information": sum(1 for entry in entries if _location_available(entry)),
        "named_location_transactions": len(named),
        "located_transactions": len(located),
        "coordinate_transactions": len(coordinate_backed),
        "geocoded_transactions": len(geocoded),
        "unlocated_transactions": len(entries) - len(located),
        "location_status_counts": {
            status: status_counts.get(status, 0)
            for status in sorted(VALID_LOCATION_STATUSES)
        },
        "named_only_transactions": status_counts.get("named_only", 0),
        "address_only_transactions": status_counts.get("address_only", 0),
        "invalid_coordinate_transactions": status_counts.get("invalid_coordinates", 0),
        "unavailable_location_transactions": sum(1 for entry in entries if not _location_available(entry)),
        "ambiguous_location_transactions": status_counts.get("ambiguous", 0),
        "pending_geocoding_transactions": status_counts.get("pending_geocoding", 0),
        "demo_transactions": sum(1 for entry in entries if entry.get("is_demo")),
        "non_demo_transactions": sum(1 for entry in entries if not entry.get("is_demo")),
        "location_coverage": location_coverage(entries),
        "total_mapped_value": round(sum(entry["amount"] for entry in located), 2),
        "flagged_transactions": len(flagged),
        "flagged_value": round(sum(_flagged_value(entry) for entry in flagged), 2),
        "high_risk_transactions": len(high_risk),
        "high_risk_value": round(sum(entry["amount"] for entry in high_risk), 2),
        "countries_count": len(countries),
        "cities_count": len(cities),
        "risk_distribution": {
            level: distribution.get(level, 0) for level in RISK_LEVEL_ORDER
        },
        "mapped_risk_distribution": {
            level: mapped_distribution.get(level, 0) for level in RISK_LEVEL_ORDER
        },
        "geocoding": geocoding_stats,
    }


def geography_filter_options(db: Session) -> dict[str, Any]:
    records = load_analysis_transactions(db)
    return _filter_options(records)


def geography_insights(
    db: Session,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    country: str | None = None,
    city: str | None = None,
    risk_level: str | None = None,
    channel: str | None = None,
    min_amount: float | str | None = None,
    max_markers: int = 2000,
    allow_geocode: bool = True,
    risk_source: str | None = None,
    source_type: str | Iterable[str] | None = None,
    location_precision: str | Iterable[str] | None = None,
    currency: str | Iterable[str] | None = None,
    dataset: str | None = None,
    investigation_page: int = 1,
    investigation_page_size: int = 100,
    investigation_signal: str | None = None,
) -> dict[str, Any]:
    filters = parse_geo_filters(
        start_date=start_date,
        end_date=end_date,
        country=country,
        city=city,
        risk_level=risk_level,
        channel=channel,
        min_amount=min_amount,
        risk_source=risk_source,
        source_type=source_type,
        location_precision=location_precision,
        currency=currency,
        dataset=dataset,
    )
    entries, options, records = _base_entries(db, filters)
    geocoding_stats = _resolve_missing_coordinates(
        db, entries, allow_geocode=allow_geocode
    )

    located = [
        entry for entry in entries
        if entry.get("latitude") is not None
        and entry.get("longitude") is not None
    ]
    located.sort(
        key=lambda entry: (
            SEVERITY_RANK.get(entry["risk_level"], 0),
            entry["amount"],
        ),
        reverse=True,
    )
    markers = [_marker(entry) for entry in located[: max(1, min(max_markers, 5000))]]
    countries = _country_aggregates(entries)
    cities = _city_aggregates(entries)
    high_risk_locations = [
        item for item in cities if item["high_risk_count"] > 0
    ][:25]
    unusual = _unusual_locations(cities)
    trend = _trend(entries)
    channel_analytics = build_channel_analytics(entries)
    summary = _summary(entries, geocoding_stats, len(records), filters.risk_source)
    available = bool(located)

    if not entries:
        reason = "No transactions match the selected filters."
    elif summary["located_transactions"] == 0:
        if summary["named_location_transactions"] == 0:
            reason = (
                "No transaction location fields are stored. The map does not "
                "invent coordinates or locations."
            )
        elif not geocoding_stats.get("enabled"):
            reason = (
                "Location names are present, but coordinates are unavailable. "
                "Enable optional geocoding (FINAUDIT_GEOCODING_ENABLED=true) or "
                "import latitude/longitude columns."
            )
        else:
            reason = (
                "Location names are present, but the optional geocoder could not "
                "resolve them. No coordinates were fabricated."
            )
    else:
        reason = None

    return {
        "available": available,
        "reason": reason,
        "summary": summary,
        "markers": markers,
        "countries": countries,
        "high_risk_countries": [
            item for item in countries if item["high_risk_count"] > 0
        ],
        "cities": cities,
        "high_risk_locations": high_risk_locations,
        "unusual_locations": unusual,
        "trend": trend,
        "channel_analytics": channel_analytics,
        "geographic_risk_signals": geographic_risk_signals(entries, unusual),
        "missing_location_analysis": missing_location_analysis(entries),
        "location_investigation": location_investigation(
            entries,
            page=investigation_page,
            page_size=investigation_page_size,
            filter_signal=investigation_signal,
        ),
        "location_coverage": summary["location_coverage"],
        "filters": filters.as_dict(),
        "options": options,
        "geocoding": geocoding_stats,
        "notice": (
            "Every marker comes from a stored transaction. Risk levels follow "
            f"the '{filters.risk_source}' classification source; imported CSV "
            "labels are provenance only and are not proof of fraud. Alerts are "
            "anomaly indicators for human review, not fraud convictions. "
            "Missing location is a data-quality signal, not fraud. Location "
            "provenance is schema-free and not persisted to new database columns."
        ),
    }


def geography_map(
    db: Session,
    **kwargs: Any,
) -> dict[str, Any]:
    data = geography_insights(db, **kwargs)
    return {
        "available": data["available"],
        "reason": data["reason"],
        "summary": data["summary"],
        "markers": data["markers"],
        "channel_analytics": data["channel_analytics"],
        "geographic_risk_signals": data["geographic_risk_signals"],
        "missing_location_analysis": data["missing_location_analysis"],
        "location_coverage": data["location_coverage"],
        "filters": data["filters"],
        "options": data["options"],
        "geocoding": data["geocoding"],
        "notice": data["notice"],
    }


def geography_countries(db: Session, **kwargs: Any) -> dict[str, Any]:
    data = geography_insights(db, **kwargs)
    return {
        "available": data["available"],
        "reason": data["reason"],
        "summary": data["summary"],
        "countries": data["countries"],
        "high_risk_countries": data["high_risk_countries"],
    }


def geography_cities(db: Session, **kwargs: Any) -> dict[str, Any]:
    data = geography_insights(db, **kwargs)
    return {
        "available": data["available"],
        "reason": data["reason"],
        "summary": data["summary"],
        "cities": data["cities"],
        "high_risk_locations": data["high_risk_locations"],
        "unusual_locations": data["unusual_locations"],
    }


def geography_high_risk_locations(db: Session, **kwargs: Any) -> dict[str, Any]:
    data = geography_insights(db, **kwargs)
    return {
        "available": data["available"],
        "reason": data["reason"],
        "summary": data["summary"],
        "high_risk_locations": data["high_risk_locations"],
        "unusual_locations": data["unusual_locations"],
    }


def geography_trend(db: Session, **kwargs: Any) -> dict[str, Any]:
    data = geography_insights(db, **kwargs)
    return {
        "available": data["available"],
        "reason": data["reason"],
        "summary": data["summary"],
        "trend": data["trend"],
    }
