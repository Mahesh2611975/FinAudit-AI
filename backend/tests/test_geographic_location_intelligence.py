"""Schema-free evidence, coverage, risk signals, and demo isolation tests.

All database tests use isolated temporary in-memory SQLite; no preserved DB,
schema, historical transaction, risk alert, RAG DB, .env, or backup is touched.
"""
from __future__ import annotations

import json
import math

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.geo_analytics import (
    _investigation_signal,
    _is_demo_transaction,
    _summary,
    geographic_risk_signals,
    geography_insights,
    location_investigation,
    missing_location_analysis,
    parse_geo_filters,
)
from app.geocoding import resolve_locations
from app.location.location_confidence import confidence_for_location, location_display_label
from app.location.location_coverage import location_coverage
from app.location.location_enrichment import enrich_location
from app.location.location_extractor import extract_location
from app.location.location_matcher import LocationReference, match_reference, reference_coordinates
from app.location.location_validator import validate_coordinates
from app.models import AuditRun, RiskAlert, TransactionRecord


# --- Evidence extraction ----------------------------------------------------
def test_explicit_coordinates_highest_priority_and_original_preserved():
    ev = extract_location({
        "latitude": "23.0", "longitude": "72.5", "address": "1 Main St",
        "city": "City", "state": "State", "country": "Country",
    }, source_kind="bank")
    assert ev.latitude == 23.0 and ev.longitude == 72.5
    assert ev.location_source == "csv_coordinates" and ev.location_precision == "coordinate"
    assert ev.location_status == "mapped"
    assert ev.original["address"] == "1 Main St" and ev.original["latitude"] == "23.0"


def test_address_extraction_not_exact_coordinate():
    ev = extract_location({"address": "1 Main St", "city": "City", "country": "Country"})
    assert ev.location_source == "csv_address" and ev.location_precision == "address"
    assert ev.latitude is None and ev.longitude is None


def test_atm_pos_terminal_evidence():
    ev = extract_location({"atm_id": "ATM-1", "address": "Terminal Rd", "terminal_id": "T-1"}, source_kind="atm_pos")
    assert ev.location_source == "atm_terminal" and ev.location_precision == "terminal"
    assert ev.original["atm_id"] == "ATM-1"


def test_city_level_evidence_not_exact_coordinate():
    ev = extract_location({"city": "Ahmedabad", "state": "Gujarat", "country": "India"})
    assert ev.location_source == "csv_city" and ev.location_precision == "city"
    assert ev.latitude is None and ev.longitude is None


def test_no_location_information_unavailable():
    ev = extract_location({"amount": 999, "upi_ref": "123456", "description": "JOHN", "merchant": "Acme"})
    assert ev.location_status == "unavailable" and ev.location_source == "unavailable"
    assert ev.latitude is None and ev.city is None and ev.country is None


@pytest.mark.parametrize("lat,lng", [
    (91, 0), (0, 181), (-91, 0), (0, -181), (math.nan, 0), (0, math.inf), (math.inf, 0),
    ("nan", "0"), ("0", "nan"), ("x", "y"), (None, 0), (0, None),
])
def test_invalid_out_of_range_nan_infinity_coordinates_rejected(lat, lng):
    assert validate_coordinates(lat, lng) is None
    ev = extract_location({"latitude": lat, "longitude": lng, "city": "City"})
    assert ev.latitude is None and ev.longitude is None
    assert ev.location_status in {"invalid", "pending_geocoding", "named_only"}


def test_ambiguous_and_conflicting_evidence_not_promoted():
    # No explicit valid coordinate wins over city-only when coordinate pair invalid;
    # invalid pair is not silently treated as city coordinate.
    ev = extract_location({"latitude": 999, "longitude": 999, "city": "City"})
    assert ev.location_status == "invalid" and ev.latitude is None
    # Conflicting source data is not fabricated into a verified location.
    result = enrich_location({"city": "City", "latitude": "nan", "longitude": "nan"})
    assert result.location_confidence in {"invalid", "unknown", "low"}
    assert result.latitude is None and result.longitude is None


# --- Provenance -------------------------------------------------------------
def test_schema_free_location_result_exposes_required_fields():
    result = enrich_location(
        {"latitude": 1, "longitude": 2, "address": "A", "city": "C", "country": "X"},
        source_type="bank", source_file="bank.csv", original_raw={"raw": "x"},
    )
    data = result.as_dict()
    for key in (
        "location_original", "location_source", "location_precision", "source_type",
        "location_status", "location_confidence", "location_evidence", "location_display_label",
    ):
        assert key in data, key
    assert data["source_type"] == "bank"
    assert data["location_original"]["source_file"] == "bank.csv"
    assert data["location_original"]["original_raw"] == {"raw": "x"}


def test_confidence_is_deterministic_not_probability():
    assert confidence_for_location(location_source="csv_coordinates", has_valid_coordinates=True) == "high"
    assert confidence_for_location(location_source="csv_address", has_address=True) == "medium"
    assert confidence_for_location(location_source="csv_city", has_city_level=True) == "low"
    assert confidence_for_location(location_source="unavailable") == "unknown"
    assert confidence_for_location(location_source="csv_coordinates", location_status="invalid") == "invalid"
    assert location_display_label(city="City", country="Country") == "City, Country"


# --- Merchant / terminal matching ------------------------------------------
def _verified_ref(**kw) -> LocationReference:
    base = dict(
        reference_id="ref-1", merchant_id="MID-1", terminal_id="TERM-1",
        merchant_name="Acme Store", address="1 Main St", city="City", country="Country",
        latitude=23.0, longitude=72.5, reference_source="authorized_reference",
        verification_status="verified", tenant_id="tenant-a", owner_user_id=1,
    )
    base.update(kw)
    return LocationReference(**base)


def test_exact_terminal_match():
    match = match_reference({"terminal_id": "TERM-1"}, [_verified_ref()])
    assert match.match_type == "exact_terminal_id" and not match.review_required
    assert reference_coordinates(match.reference) == (23.0, 72.5)
    result = enrich_location({"terminal_id": "TERM-1"}, source_type="atm_pos", references=[_verified_ref()])
    assert result.location_source in {"atm_terminal", "pos_terminal", "merchant_reference"}
    assert result.location_precision in {"terminal", "merchant"}
    assert result.latitude == 23.0 and result.longitude == 72.5


def test_exact_merchant_id_match():
    match = match_reference({"merchant_id": "MID-1"}, [_verified_ref()])
    assert match.match_type == "exact_merchant_id" and not match.review_required
    result = enrich_location({"merchant_id": "MID-1"}, source_type="bank", references=[_verified_ref(terminal_id=None)])
    assert result.location_source == "merchant_reference" and result.location_precision == "merchant"
    assert result.latitude == 23.0 and result.longitude == 72.5


def test_unverified_merchant_match_not_verified_location():
    ref = _verified_ref(verification_status="unverified")
    match = match_reference({"merchant_id": "MID-1"}, [ref])
    assert not match.matched
    result = enrich_location({"merchant_id": "MID-1"}, references=[ref])
    assert result.latitude is None and result.location_confidence == "unknown"


def test_fuzzy_match_requires_review_and_not_auto_verified():
    match = match_reference({"merchant_name": "Acme Stor"}, [_verified_ref(merchant_id=None, terminal_id=None)])
    assert match.match_type == "fuzzy_merchant_name" and match.review_required
    result = enrich_location({"merchant_name": "Acme Stor"}, references=[_verified_ref(merchant_id=None, terminal_id=None)])
    assert result.latitude is None and result.review_required
    assert result.match_candidate is not None


def test_no_reference_available_explicit_unavailable():
    match = match_reference({"merchant_id": "MID-1"}, [])
    assert not match.matched and match.match_type == "none"
    result = enrich_location({"merchant_id": "MID-1"}, references=[])
    assert result.location_source == "unavailable" and result.location_status == "unavailable"


def test_reference_does_not_override_explicit_transaction_coordinates():
    result = enrich_location(
        {"latitude": 10, "longitude": 20, "terminal_id": "TERM-1"},
        references=[_verified_ref(latitude=99, longitude=99)],
    )
    assert result.latitude == 10 and result.longitude == 20
    assert result.location_source == "csv_coordinates"


# --- Geocoding --------------------------------------------------------------
def test_geocoding_disabled_no_network_no_db_write(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path/'geo.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        before = db.query(RiskAlert).count()
        resolved, stats = resolve_locations(db, [{"city": "City", "state": "State", "country": "Country"}], allow_network=False, persist_cache=False)
        assert resolved == {}
        assert stats["network_lookups"] == 0
        assert db.query(RiskAlert).count() == before


def test_geocoding_timeout_and_failure_safe_no_cache_write(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path/'geo.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    def fail(*args, **kwargs):
        raise TimeoutError("provider timeout")
    monkeypatch.setattr("app.geocoding.httpx.get", fail)
    monkeypatch.setenv("FINAUDIT_GEOCODING_ENABLED", "true")
    with Session() as db:
        resolved, stats = resolve_locations(
            db, [{"city": "City", "country": "Country"}],
            allow_network=True, persist_cache=False,
        )
        assert resolved == {}
        assert stats["errors"] == 1 and stats["network_lookups"] == 1
        assert db.query(TransactionRecord).count() == 0


def test_geocoding_result_provenance_address_derived_not_exact_gps(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path/'geo.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    def ok(*args, **kwargs):
        class R:
            def raise_for_status(self): return None
            def json(self): return [{"lat": "23.0", "lon": "72.5", "display_name": "City, Country"}]
        return R()
    monkeypatch.setattr("app.geocoding.httpx.get", ok)
    monkeypatch.setenv("FINAUDIT_GEOCODING_ENABLED", "true")
    with Session() as db:
        resolved, stats = resolve_locations(
            db, [{"city": "City", "country": "Country"}],
            allow_network=True, persist_cache=False,
        )
        key = "city|country"
        # location_key order is city|state|country
        key = next(iter(resolved))
        assert resolved[key]["source"] == "nominatim"
        assert resolved[key]["latitude"] == 23.0 and resolved[key]["longitude"] == 72.5
        assert stats["network_lookups"] == 1


# --- Coverage ---------------------------------------------------------------
def test_location_coverage_no_double_counting_mixed_precision():
    rows = [
        {"location_status": "mapped", "location_source": "csv_coordinates", "location_precision": "coordinate", "latitude": 1, "longitude": 2, "city": "C"},
        {"location_status": "address_only", "location_source": "csv_address", "location_precision": "address", "address": "1 Main St"},
        {"location_status": "named_only", "location_source": "csv_city", "location_precision": "city", "city": "C"},
        {"location_status": "unavailable", "location_source": "unavailable", "location_precision": "unknown"},
        {"location_status": "invalid_coordinates", "location_source": "unavailable", "location_precision": "unknown"},
        {"location_status": "ambiguous", "location_source": "unavailable", "location_precision": "unknown"},
    ]
    cov = location_coverage(rows + [{"location_status": "mapped", "location_source": "csv_coordinates", "location_precision": "coordinate", "latitude": 1, "longitude": 2, "city": "C"}])
    assert cov["total_eligible_transactions"] == 7
    assert cov["transactions_with_valid_coordinates"] == 2
    assert cov["transactions_with_address_evidence"] == 1
    assert cov["city_level_location_records"] == 1
    assert cov["unavailable_location_count"] == 3
    assert cov["invalid_location_count"] == 1
    assert cov["ambiguous_location_count"] == 1
    assert cov["location_coverage_percentage"] == round(4 / 7 * 100, 2)
    assert cov["definitions"]["separate_availability_from_precision"] is True


def test_four_kpi_metrics_share_filtered_population_and_zero_denominator_safe():
    entries = [
        _entry(record=TransactionRecord(id=1, transaction_id="A", amount=1, currency="INR")),
        _entry(record=TransactionRecord(id=2, transaction_id="B", amount=1, currency="USD"), latitude=None, longitude=None, location_status="unavailable", location_source="unavailable", location_precision="unknown", city=None, state=None, country=None),
        _entry(record=TransactionRecord(id=3, transaction_id="C", amount=1, currency="EUR"), latitude=None, longitude=None, location_status="invalid_coordinates", location_source="unavailable", location_precision="unknown", city=None, state=None, country=None),
    ]
    summary = _summary(entries, {}, total_records=3)
    total = summary["total_transactions"]
    located = summary["located_transactions"]
    assert total == 3 and located == 1
    assert summary["unavailable_location_transactions"] == 2
    coverage = summary["location_coverage"]
    assert coverage["total_eligible_transactions"] == total
    assert coverage["transactions_with_valid_coordinates"] == located
    assert round(located / total * 100, 2) == 33.33
    empty = _summary([], {}, total_records=0)
    assert empty["total_transactions"] == 0 and empty["located_transactions"] == 0
    assert empty["location_coverage"]["location_coverage_percentage"] == 0.0


def test_location_status_reconciliation_address_city_invalid_missing():
    from app.geo_analytics import _location_status
    assert _location_status(TransactionRecord(transaction_id="x", location_status="address_only")) == "address_only"
    assert _location_status(TransactionRecord(transaction_id="x", location_status="named_only", city="City")) == "named_only"
    assert _location_status(TransactionRecord(transaction_id="x", location_status="invalid_coordinates")) == "invalid_coordinates"
    assert _location_status(TransactionRecord(transaction_id="x", location_status="mapped")) == "unavailable"
    assert _location_status(TransactionRecord(transaction_id="x", location_status="unavailable")) == "unavailable"


def test_missing_location_not_fraud_signal():
    entry = {"location_status": "unavailable", "location_source": "unavailable", "location_precision": "unknown", "flagged": False, "risk_level": "low", "linked_alert_count": 0, "record": TransactionRecord(id=1)}
    assert _investigation_signal(entry) == "missing_location_data_quality_review"
    assert entry["flagged"] is False


def test_multiple_risk_levels_and_currencies_in_summary():
    entries = [
        _entry(risk_level="low", currency="INR", amount=1),
        _entry(risk_level="medium", currency="USD", amount=2),
        _entry(risk_level="high", currency="EUR", amount=3),
        _entry(risk_level="critical", currency="UNKNOWN", amount=4),
    ]
    summary = _summary(entries, {}, total_records=4)
    assert sum(summary["risk_distribution"].values()) == 4
    assert summary["risk_distribution"] == {"low": 1, "medium": 1, "high": 1, "critical": 1}
    assert summary["location_coverage"]["total_eligible_transactions"] == 4


def _entry(**kw):
    base = {
        "record": TransactionRecord(id=1, transaction_id="T1", amount=1, currency="INR"),
        "amount": 1.0, "currency": "INR", "risk_level": "low", "risk_score": 0,
        "calculated_risk_level": "low", "imported_risk_level": None, "risk_is_imported": False,
        "flagged": False, "reason": "", "country": "Country", "state": "State", "city": "City",
        "latitude": 1.0, "longitude": 2.0, "location_source": "stored", "location_status": "mapped",
        "location_precision": "coordinate", "location_original": {}, "source_type": "unknown",
        "location_confidence": "high", "location_evidence": [], "location_display_label": "City",
        "source_file": "f.csv", "source_row": 1, "is_demo": False, "dataset": "non_demo",
        "alert_ids": [], "linked_alert_count": 0, "channel": "Unknown", "channel_source": "unknown",
        "merchant": "Acme", "investigation_signal": "no_geographic_risk_signal",
    }
    base.update(kw)
    return base


# --- Geographic risk signals ------------------------------------------------
def test_geographic_risk_signals_traceable_not_overwriting_risk():
    entries = [
        _entry(record=TransactionRecord(id=1, transaction_id="A", amount=1, currency="INR"), transaction_id="A", risk_level="high", flagged=True, alert_ids=["AL1"]),
        _entry(record=TransactionRecord(id=2, transaction_id="B", amount=1, currency="INR"), transaction_id="B", risk_level="critical", flagged=True, alert_ids=["AL2"]),
    ]
    signals = geographic_risk_signals(entries)
    assert signals["repeated_high_risk_at_location"]
    assert signals["repeated_high_risk_at_location"][0]["transaction_ids"] == ["A", "B"]
    assert signals["note"].startswith("Signals are explainable leads")
    assert entries[0]["risk_level"] == "high" and entries[0]["risk_score"] == 0


def test_location_investigation_pagination_and_filtering():
    entries = [_entry(record=TransactionRecord(id=i, transaction_id=f"T{i}", amount=1, currency="INR")) for i in range(1, 6)]
    page = location_investigation(entries, page=2, page_size=2)
    assert page["total"] == 5 and page["page"] == 2 and page["total_pages"] == 3
    assert len(page["items"]) == 2
    filtered = location_investigation(entries, page=1, page_size=50, filter_signal="no_geographic_risk_signal")
    assert filtered["total"] == 5


def test_missing_location_analysis_reasons():
    rows = [_entry(location_status="invalid_coordinates", latitude=None, longitude=None), _entry(location_status="unavailable", latitude=None, longitude=None, city=None, state=None, country=None)]
    missing = missing_location_analysis(rows)
    assert len(missing) == 2
    assert missing[0]["not_fraud_indicator"] is True
    assert "Invalid coordinates" in missing[0]["unavailable_reason"]
    assert missing[1]["data_quality_review"] is True


# --- Demo data isolation ----------------------------------------------------
def test_demo_detection_uses_batch_source_metadata_not_only_id_prefix():
    run = AuditRun(id=17, filename="finaudit_geographic_transactions_demo.csv", source_files=json.dumps(["finaudit_geographic_transactions_demo.csv"]), row_count=100, finding_count=0)
    rec = TransactionRecord(id=1, transaction_id="NOT-DEMO-PREFIX", source_file="finaudit_geographic_transactions_demo.csv", audit_run_id=17)
    assert _is_demo_transaction(rec, {17: run}, {17}) is True
    # A transaction ID prefix alone is not enough.
    rec2 = TransactionRecord(id=2, transaction_id="GEO-DEMO-0001", source_file="company-statement.csv", audit_run_id=99)
    assert _is_demo_transaction(rec2, {}, set()) is False


def test_demo_data_not_silently_mixed_and_labelled(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path/'demo.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        prod_run = AuditRun(filename="company.csv", source_files=json.dumps(["company.csv"]), row_count=1, finding_count=0)
        demo_run = AuditRun(filename="finaudit_geographic_transactions_demo.csv", source_files=json.dumps(["finaudit_geographic_transactions_demo.csv"]), row_count=1, finding_count=0)
        db.add_all([prod_run, demo_run]); db.flush()
        db.add(TransactionRecord(audit_run_id=prod_run.id, transaction_id="P1", source_file="company.csv", amount=10, currency="INR", city="City", country="Country", latitude=1, longitude=2, location_status="mapped", direction="debit"))
        db.add(TransactionRecord(audit_run_id=demo_run.id, transaction_id="GEO-DEMO-0001", source_file="finaudit_geographic_transactions_demo.csv", amount=10, currency="INR", city="City", country="Country", latitude=1, longitude=2, location_status="mapped", direction="debit"))
        db.commit()
        # Existing rows are not modified by analytics.
        assert db.query(TransactionRecord).count() == 2
        non_demo = geography_insights(db, dataset="non_demo")
        assert non_demo["summary"]["total_transactions"] == 1
        assert non_demo["summary"]["non_demo_transactions"] == 1
        assert non_demo["summary"]["demo_transactions"] == 0
        demo = geography_insights(db, dataset="demo")
        assert demo["summary"]["total_transactions"] == 1
        assert demo["summary"]["demo_transactions"] == 1
        assert demo["markers"][0]["is_demo"] is True
        all_data = geography_insights(db, dataset="all")
        assert all_data["summary"]["total_transactions"] == 2
        # No risk alerts created or changed.
        assert db.query(RiskAlert).count() == 0
        assert db.query(TransactionRecord).count() == 2


def test_parse_geo_filters_new_schema_free_filters_and_validation():
    filters = parse_geo_filters(source_type="phonepe,unknown", location_precision="coordinate,city", currency="INR,UNKNOWN", dataset="non_demo")
    assert filters.source_type == ("phonepe", "unknown")
    assert filters.location_precision == ("coordinate", "city")
    assert filters.currency == ("INR", "UNKNOWN")
    assert filters.dataset == "non_demo"
    with pytest.raises(Exception):
        parse_geo_filters(location_precision="gps")
    with pytest.raises(Exception):
        parse_geo_filters(dataset="everything")


def test_no_schema_change_transaction_columns():
    cols = {c.name for c in TransactionRecord.__table__.columns}
    assert "location_source" not in cols and "location_precision" not in cols and "location_original" not in cols and "source_type" not in cols
    assert "location_status" in cols and "location_original" not in cols
