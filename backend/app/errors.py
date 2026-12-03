"""Centralized safe error responses and redacted server-side diagnostics.

Client-facing code must never return exception text, SQLAlchemy details, stack
traces or internal paths.  This module provides the single mechanism used by
API handlers and workflow state for both purposes:

* fixed, safe public messages for unexpected exceptions;
* an explicit marker for validation errors whose text is intentionally
  user-facing;
* diagnostic logging that strips credentials, tokens and database URLs before
  anything reaches the server log.
"""
from __future__ import annotations

import hashlib
import logging
import re
import traceback
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fastapi import HTTPException

REDACTED = "[REDACTED]"


class UserFacingError(Exception):
    """Base marker for exception text that is safe to show to a client."""


class UserFacingValueError(UserFacingError, ValueError):
    """A validation error whose message is safe and useful to clients."""


# Fixed public text.  Never derive these from exception objects.
AGENT_STEP_FAILURE = "Agent step failed. Check backend logs for details."
AGENT_WORKFLOW_FAILURE = "Agent workflow failed. Check backend logs for details."
ASSISTANT_AGENT_FAILURE = "Agent failed. Check backend logs for details."
DATABASE_PROBE_FAILURE = "Database status probe failed."
DOCUMENT_INGEST_FAILURE = "Could not ingest document. Check that it is a supported CSV/PDF file."
FILE_READ_FAILURE = "Could not read file. Check that it is a valid CSV or Excel file."
INVALID_AGENT_OUTPUT = "Invalid agent output."
INVALID_INPUT = "Invalid input."
INVOICE_IMPORT_FAILURE = "Could not create invoice from file. Check the CSV data and try again."
INVOICE_READ_FAILURE = "Invoice file could not be read. Check the file format and contents."
OWNERSHIP_VIOLATION = "This record is not available for modification."
PERSISTENCE_FAILURE = "Persistence failed. Check backend logs for details."
RATE_LIMIT_EXCEEDED = "Too many requests. Try again shortly."
PURCHASE_ORDER_IMPORT_FAILURE = "Could not import purchase order. Check the CSV data and try again."
GOODS_RECEIPT_IMPORT_FAILURE = "Could not import goods receipt. Check the CSV data and try again."
RAG_RETRIEVAL_FAILURE = "Evidence retrieval is unavailable. Check backend logs for details."
RISK_ANALYSIS_FAILURE = "Risk analysis failed. Check backend logs for details."
STORE_FAILURE = "Could not store document."
VENDOR_INVESTIGATION_FAILURE = "Vendor investigation failed. Check backend logs for details."
WORKFLOW_FAILURE = "Workflow failed. Check backend logs for details."

CSV_READ_FAILURE = "Could not read CSV. Check that it is a comma-separated UTF-8 file."
EXCEL_READ_FAILURE = "Could not read Excel workbook. Check that it is a valid Excel file."


_SECRET_KEY_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|apikey|authorization|"
    r"access[_-]?key|private[_-]?key|dsn|database[_-]?url|connection[_-]?string)\b"
    r"\s*[:=]\s*([^\s,;]+)"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_DATABASE_URL_RE = re.compile(
    r"(?i)\b(?:postgres(?:ql)?|mysql|mariadb|sqlite(?:\+[a-z0-9]+)?|"
    r"mongodb(?:\+srv)?|redis|oracle)://[^\s\"']+"
)
_URL_CREDENTIALS_RE = re.compile(
    r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s:/@]+:[^\s/@]+@"
)
_LONG_TOKEN_RE = re.compile(r"\b[A-Fa-f0-9]{32,}\b")


def redact_diagnostic(value: Any) -> str:
    """Remove secrets from text before it is written to a server log."""
    text = str(value)
    text = _JWT_RE.sub("[REDACTED_JWT]", text)
    text = _BEARER_RE.sub("Bearer [REDACTED]", text)
    text = _DATABASE_URL_RE.sub("[REDACTED_DATABASE_URL]", text)
    text = _URL_CREDENTIALS_RE.sub(r"\1[REDACTED_CREDENTIALS]@", text)
    text = _SECRET_KEY_RE.sub(r"\1=[REDACTED]", text)
    text = _LONG_TOKEN_RE.sub("[REDACTED_TOKEN]", text)
    return text


def _traceback_summary(exc: BaseException) -> str:
    frames = traceback.extract_tb(exc.__traceback__)[-8:]
    if not frames:
        return "trace=none"
    rendered = " -> ".join(
        f"{frame.filename.rsplit('/', 1)[-1]}:{frame.lineno}:{frame.name}"
        for frame in frames
    )
    return f"trace={rendered}"


def diagnostic_summary(exc: BaseException, *, include_message: bool = True) -> str:
    """Build a server-only diagnostic snapshot with a content-free fingerprint.

    ``include_message`` is disabled for parser/file handlers, where an exception
    message can contain financial document contents.  The fingerprint still
    correlates repeated failures without logging those contents.
    """
    message = str(exc)
    fingerprint = hashlib.sha256(message.encode("utf-8", "replace")).hexdigest()[:12]
    parts = [
        f"type={type(exc).__name__}",
        f"fingerprint={fingerprint}",
    ]
    if include_message:
        parts.append(f"detail={redact_diagnostic(message)}")
    parts.append(_traceback_summary(exc))
    return "; ".join(parts)


def log_technical_error(
    exc: BaseException,
    *,
    context: str,
    logger: logging.Logger | None = None,
    include_message: bool = True,
) -> None:
    """Log a redacted diagnostic. Never use this output in an API response."""
    target = logger or logging.getLogger("app.errors")
    target.error(
        "%s: %s",
        redact_diagnostic(context),
        diagnostic_summary(exc, include_message=include_message),
    )


def public_error_text(exc: BaseException, *, default: str) -> str:
    """Return intentional user-facing text, otherwise a fixed safe message.

    Only exceptions explicitly marked as user-facing (or fixed authorization
    errors) can carry their own text to a client.  SQLAlchemy errors, parsers,
    token failures and arbitrary runtime errors always receive ``default``.
    """
    if isinstance(exc, UserFacingError):
        return str(exc) or default
    return default


def safe_http_exception(
    exc: BaseException,
    *,
    status_code: int,
    default: str,
    headers: dict[str, str] | None = None,
) -> "HTTPException":
    """Create a schema-compatible HTTPException without exposing raw details.

    FastAPI is imported lazily so operator-only migration CLIs can import this
    module without pulling the web stack into their process.
    """
    from fastapi import HTTPException

    return HTTPException(
        status_code=status_code,
        detail=public_error_text(exc, default=default),
        headers=headers,
    )
