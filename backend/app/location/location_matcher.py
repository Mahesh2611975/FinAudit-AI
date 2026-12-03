"""Conservative matching against authorized in-memory location references.

No reference database is created or read. Reference records must be supplied by
a caller that has already authorized them for the current tenant/user. Exact
identifier matches are verified evidence; fuzzy merchant-name matches are only
suggested for human review and never silently become verified locations.
"""
from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Iterable

from .location_validator import validate_coordinates

VERIFIED_STATUSES = frozenset({"verified", "authorized", "active"})
MIN_FUZZY_NAME_SIMILARITY = 0.86


@dataclass(frozen=True)
class LocationReference:
    """An authorized merchant/terminal reference. No persistent storage."""

    reference_id: str | None = None
    merchant_id: str | None = None
    terminal_id: str | None = None
    merchant_name: str | None = None
    address: str | None = None
    city: str | None = None
    state: str | None = None
    country: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    reference_source: str | None = None
    verification_status: str | None = None
    tenant_id: str | None = None
    owner_user_id: int | None = None


@dataclass(frozen=True)
class LocationMatch:
    matched: bool
    reference: LocationReference | None
    match_type: str
    review_required: bool
    reason: str


def _norm(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().split())


def _exact(left: Any, right: Any) -> bool:
    return bool(_norm(left)) and _norm(left) == _norm(right)


def _verified(ref: LocationReference) -> bool:
    return _norm(ref.verification_status) in VERIFIED_STATUSES


def _reference_is_usable(ref: LocationReference) -> bool:
    """Require verified reference data; never invent reference records."""
    return _verified(ref) and (
        bool(_norm(ref.terminal_id) or _norm(ref.merchant_id) or _norm(ref.merchant_name))
        or bool(ref.address or ref.city or ref.country or (ref.latitude is not None and ref.longitude is not None))
    )


def match_reference(
    row: dict[str, Any],
    references: Iterable[LocationReference],
    *,
    terminal_id_keys: tuple[str, ...] = ("terminal_id", "atm_id", "pos_id"),
    merchant_id_keys: tuple[str, ...] = ("merchant_id", "mid", "store_id"),
    merchant_name_keys: tuple[str, ...] = ("merchant_name", "merchant", "vendor", "name"),
) -> LocationMatch:
    """Match exact IDs first; fuzzy names require review and are not verified.

    Callers must filter ``references`` to the current authorized tenant/user
    before calling. ``owner_user_id``/``tenant_id`` are informational only here.
    """
    refs = [r for r in references if _reference_is_usable(r)]
    terminal_values = [row.get(k) for k in terminal_id_keys]
    merchant_ids = [row.get(k) for k in merchant_id_keys]
    merchant_names = [row.get(k) for k in merchant_name_keys]

    # Exact terminal identifier is the strongest match.
    for value in terminal_values:
        for ref in refs:
            if _exact(value, ref.terminal_id):
                return LocationMatch(True, ref, "exact_terminal_id", False, "Exact terminal identifier match.")

    # Exact merchant identifier.
    for value in merchant_ids:
        for ref in refs:
            if _exact(value, ref.merchant_id):
                return LocationMatch(True, ref, "exact_merchant_id", False, "Exact merchant identifier match.")

    # Exact merchant name is not enough for fuzzy verification, but exact string
    # match against an authorized verified reference can suggest review.
    for value in merchant_names:
        for ref in refs:
            if _exact(value, ref.merchant_name):
                return LocationMatch(True, ref, "exact_merchant_name", True, "Exact merchant name match; verify for location evidence.")

    # Fuzzy name matching only proposes candidates; never auto-verified.
    best: tuple[float, LocationReference] | None = None
    for value in merchant_names:
        if not _norm(value):
            continue
        for ref in refs:
            if not _norm(ref.merchant_name):
                continue
            score = SequenceMatcher(None, _norm(value), _norm(ref.merchant_name)).ratio()
            if score >= MIN_FUZZY_NAME_SIMILARITY and (best is None or score > best[0]):
                best = (score, ref)
    if best is not None:
        return LocationMatch(True, best[1], "fuzzy_merchant_name", True, "Fuzzy merchant-name candidate requires human review; not verified location evidence.")

    return LocationMatch(False, None, "none", False, "No authorized reference match.")


def reference_coordinates(ref: LocationReference | None) -> tuple[float, float] | None:
    """Return validated coordinates from a verified reference; never invent."""
    if ref is None or not _verified(ref):
        return None
    return validate_coordinates(ref.latitude, ref.longitude)
