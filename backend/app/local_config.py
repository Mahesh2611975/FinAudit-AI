"""Fail-closed configuration for explicitly enabled writable local development.

This module is separate from :mod:`app.auth` demo mode on purpose. Demo mode is
a read-only browser convenience backed by an in-memory principal. Writable local
development is a different context: it writes to a disposable SQLite database
that is selected only when every safety condition is met.

No code here creates, migrates, deletes or opens a database. It validates
operator-supplied configuration and, when development mode is enabled, replaces
the *process-local* database/RAG environment variables with the explicitly
declared disposable paths. No ``.env`` file is edited.

All rejection messages are safe to log: they name variables and required
properties, never secret values.
"""
from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy.engine import make_url
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

BASE_DIR = Path(__file__).resolve().parents[1]

DEV_MODE_ENV = "FINAUDIT_LOCAL_DEV_MODE"
DEV_DATABASE_URL_ENV = "FINAUDIT_DEV_DATABASE_URL"
DEV_RAG_DB_PATH_ENV = "FINAUDIT_DEV_RAG_DB_PATH"
DEV_BIND_HOST_ENV = "FINAUDIT_DEV_BIND_HOST"
DEV_BOOTSTRAP_USERNAME_ENV = "FINAUDIT_DEV_BOOTSTRAP_USERNAME"
JWT_SECRET_ENV = "FINAUDIT_JWT_SECRET"
DATABASE_URL_ENV = "FINAUDIT_DATABASE_URL"
RAG_DB_PATH_ENV = "FINAUDIT_RAG_DB_PATH"
DEMO_MODE_ENV = "FINAUDIT_LOCAL_DEMO_MODE"

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_LOCAL_ENVIRONMENTS = frozenset({"local", "dev", "development", "test"})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0:0:0:0:0:0:0:1"})
_SQLITE_SUFFIXES = frozenset({".db", ".sqlite3"})
_WEAK_JWT_SECRETS = frozenset({
    "finaudit-dev-insecure-secret-change-me",
    "change-me",
    "changeme",
    "secret",
    "your-secret-key",
    "replace-with-strong-secret",
})
_JWT_SECRET_MIN_LENGTH = 32

PRESERVED_DATABASE_PATH = (BASE_DIR / "data" / "finaudit.db").resolve()
PRESERVED_RAG_PATH = (BASE_DIR / "data" / "rag" / "rag.sqlite3").resolve()
PRESERVED_DATA_DIR = PRESERVED_DATABASE_PATH.parent
PRESERVED_RAG_DIR = PRESERVED_RAG_PATH.parent
PRESERVED_BACKUPS_DIR = (BASE_DIR / "data" / "backups").resolve()

# Only these explicitly approved disposable development stores may be writable
# in writable local development. Paths are resolved before comparison; arbitrary
# nested paths under ``backend/data`` are NOT permitted. In an isolated copied
# repository test environment the same relative layout (data/dev/...) under a
# separate root is permitted; preserved/production/backup paths never are.
APPROVED_DEV_DATABASE_NAME = "finaudit-dev.db"
APPROVED_DEV_RAG_NAME = "rag.sqlite3"
APPROVED_DEV_DATABASE_REL = ("data", "dev", APPROVED_DEV_DATABASE_NAME)
APPROVED_DEV_RAG_REL = ("data", "dev", "rag", APPROVED_DEV_RAG_NAME)

HOST_REJECTION_MESSAGE = "Writable local development is loopback-only."
BOOTSTRAP_UNAVAILABLE_MESSAGE = "Local development bootstrap is unavailable."


class LocalDevelopmentConfigurationError(RuntimeError):
    """Raised when a writable development opt-in is incomplete or unsafe."""


def _approved_dev_database_path() -> Path:
    return (BASE_DIR / "data" / "dev" / APPROVED_DEV_DATABASE_NAME).resolve()


def _approved_dev_rag_path() -> Path:
    return (BASE_DIR / "data" / "dev" / "rag" / APPROVED_DEV_RAG_NAME).resolve()


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _has_relative_tail(path: Path, tail: tuple[str, ...]) -> bool:
    parts = path.parts
    n = len(tail)
    return len(parts) >= n and tuple(part.lower() for part in parts[-n:]) == tuple(t.lower() for t in tail)


def _is_backup_path(path: Path) -> bool:
    lowered = {part.lower() for part in path.parts}
    return "backups" in lowered or _is_within(path, PRESERVED_BACKUPS_DIR)


def _is_preserved_production_path(path: Path) -> bool:
    if path in {PRESERVED_DATABASE_PATH, PRESERVED_RAG_PATH}:
        return True
    # preserved application data dir / RAG dir / backups; never writable here
    return _is_within(path, PRESERVED_DATA_DIR) and not _is_approved_dev_database(path)


def _is_approved_dev_database(path: Path) -> bool:
    if path == _approved_dev_database_path():
        return True
    # isolated copied-repository test environments: same data/dev layout under a
    # separate root; never inside the real preserved data directory or backups.
    return (
        path.name == APPROVED_DEV_DATABASE_NAME
        and _has_relative_tail(path, APPROVED_DEV_DATABASE_REL)
        and not _is_within(path, PRESERVED_DATA_DIR)
        and not _is_backup_path(path)
    )


def _is_approved_dev_rag(path: Path) -> bool:
    if path == _approved_dev_rag_path():
        return True
    return (
        path.name == APPROVED_DEV_RAG_NAME
        and _has_relative_tail(path, APPROVED_DEV_RAG_REL)
        and not _is_within(path, PRESERVED_DATA_DIR)
        and not _is_backup_path(path)
    )


def _environment_name() -> str:
    return os.getenv("FINAUDIT_ENV", os.getenv("APP_ENV", "local")).strip().lower()


def _is_truthy(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in _TRUTHY


def local_dev_mode_requested() -> bool:
    """Return True only for an explicit writable development opt-in."""
    return _is_truthy(DEV_MODE_ENV)


def demo_mode_requested() -> bool:
    """Return True when the mutually exclusive demo opt-in is requested."""
    return _is_truthy(DEMO_MODE_ENV)


def configured_dev_bootstrap_username() -> str:
    """Return the explicitly named local account allowed to auto-authenticate."""
    return os.getenv(DEV_BOOTSTRAP_USERNAME_ENV, "").strip()


def local_dev_bootstrap_enabled() -> bool:
    """Return True only when the loopback dev bootstrap is fully configured."""
    return (
        local_dev_mode_requested()
        and local_development_configuration_error() is None
        and bool(configured_dev_bootstrap_username())
    )


def _is_loopback_host(host: str) -> bool:
    normalized = str(host or "").strip().lower().strip("[]")
    return normalized in _LOOPBACK_HOSTS or normalized.startswith("127.")


def host_is_loopback(host: str) -> bool:
    """Public loopback check for defense-in-depth route guards."""
    return _is_loopback_host(host)


def host_without_port(value: str) -> str:
    """Strip a port from an HTTP Host value, including bracketed IPv6."""
    raw = str(value or "").strip()
    if raw.startswith("["):
        end = raw.find("]")
        if end != -1:
            return raw[1:end].strip().lower()
    return raw.split(":", 1)[0].strip().lower()


def _jwt_secret_is_acceptable(secret: str) -> bool:
    value = str(secret or "").strip()
    return (
        len(value) >= _JWT_SECRET_MIN_LENGTH
        and value.lower() not in _WEAK_JWT_SECRETS
        and len(set(value)) >= 4
    )


def _validated_dev_database_url(raw: str | None) -> str:
    value = str(raw or "").strip()
    if not value:
        raise LocalDevelopmentConfigurationError(
            f"{DEV_MODE_ENV} requires {DEV_DATABASE_URL_ENV}."
        )
    try:
        url = make_url(value)
    except Exception as exc:  # noqa: BLE001 - parser text may echo credentials
        raise LocalDevelopmentConfigurationError(
            f"{DEV_DATABASE_URL_ENV} is not a valid SQLAlchemy URL."
        ) from exc
    if url.get_backend_name() != "sqlite" or url.query:
        raise LocalDevelopmentConfigurationError(
            f"{DEV_DATABASE_URL_ENV} must be a plain SQLite file URL."
        )
    database = str(url.database or "").strip()
    if not database or database == ":memory:" or database.startswith("file:"):
        raise LocalDevelopmentConfigurationError(
            f"{DEV_DATABASE_URL_ENV} must name a disposable SQLite file, not memory."
        )
    path = Path(database).expanduser()
    if not path.is_absolute():
        raise LocalDevelopmentConfigurationError(
            f"{DEV_DATABASE_URL_ENV} must use an absolute path."
        )
    path = path.resolve()
    if path.suffix.lower() not in _SQLITE_SUFFIXES or path.is_dir():
        raise LocalDevelopmentConfigurationError(
            f"{DEV_DATABASE_URL_ENV} must name a SQLite .db or .sqlite3 file."
        )
    if path.is_symlink():
        raise LocalDevelopmentConfigurationError(
            f"{DEV_DATABASE_URL_ENV} must not be a symlink; reject symlink escapes."
        )
    if _is_backup_path(path):
        raise LocalDevelopmentConfigurationError(
            f"{DEV_DATABASE_URL_ENV} must not point into a backups directory."
        )
    if path == PRESERVED_DATABASE_PATH or path == PRESERVED_RAG_PATH:
        raise LocalDevelopmentConfigurationError(
            f"{DEV_DATABASE_URL_ENV} must not point into the preserved application data directory."
        )
    if not _is_approved_dev_database(path):
        raise LocalDevelopmentConfigurationError(
            f"{DEV_DATABASE_URL_ENV} must point to the explicitly approved disposable "
            "development database 'backend/data/dev/finaudit-dev.db' "
            "(or the same isolated data/dev layout in a temporary copied repository); "
            "arbitrary nested paths and production databases are not permitted."
        )
    return f"sqlite:///{path.as_posix()}"


def _validated_dev_rag_path(raw: str | None) -> Path:
    value = str(raw or "").strip()
    if not value:
        raise LocalDevelopmentConfigurationError(
            f"{DEV_MODE_ENV} requires {DEV_RAG_DB_PATH_ENV}."
        )
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise LocalDevelopmentConfigurationError(
            f"{DEV_RAG_DB_PATH_ENV} must use an absolute path."
        )
    path = path.resolve()
    if path.suffix.lower() not in _SQLITE_SUFFIXES or path.is_dir():
        raise LocalDevelopmentConfigurationError(
            f"{DEV_RAG_DB_PATH_ENV} must name a SQLite .db or .sqlite3 file."
        )
    if path.is_symlink():
        raise LocalDevelopmentConfigurationError(
            f"{DEV_RAG_DB_PATH_ENV} must not be a symlink; reject symlink escapes."
        )
    if _is_backup_path(path):
        raise LocalDevelopmentConfigurationError(
            f"{DEV_RAG_DB_PATH_ENV} must not point into a backups directory."
        )
    if path == PRESERVED_RAG_PATH or path == PRESERVED_DATABASE_PATH:
        raise LocalDevelopmentConfigurationError(
            f"{DEV_RAG_DB_PATH_ENV} must not point into the preserved RAG directory."
        )
    if not _is_approved_dev_rag(path):
        raise LocalDevelopmentConfigurationError(
            f"{DEV_RAG_DB_PATH_ENV} must point to the explicitly approved disposable "
            "development RAG path 'backend/data/dev/rag/rag.sqlite3' "
            "(or the same isolated data/dev/rag layout in a temporary copied repository); "
            "arbitrary nested paths and production databases are not permitted."
        )
    return path


def local_development_configuration_error() -> str | None:
    """Return a safe rejection reason, or None when the opt-in is safe."""
    if not local_dev_mode_requested():
        return None
    environment = _environment_name()
    if environment not in _LOCAL_ENVIRONMENTS:
        return (
            "Writable local development is not allowed in a production-like "
            f"environment (FINAUDIT_ENV={environment!r})."
        )
    if demo_mode_requested():
        return (
            f"{DEV_MODE_ENV} and {DEMO_MODE_ENV} are mutually exclusive; "
            "disable demo mode before enabling writable development."
        )
    if not _jwt_secret_is_acceptable(os.getenv(JWT_SECRET_ENV, "")):
        return (
            f"{DEV_MODE_ENV} requires a strong {JWT_SECRET_ENV} so that login "
            "tokens cannot be forged locally."
        )
    try:
        _validated_dev_database_url(os.getenv(DEV_DATABASE_URL_ENV))
    except LocalDevelopmentConfigurationError as exc:
        return str(exc)
    try:
        _validated_dev_rag_path(os.getenv(DEV_RAG_DB_PATH_ENV))
    except LocalDevelopmentConfigurationError as exc:
        return str(exc)
    if not configured_dev_bootstrap_username():
        return (
            f"{DEV_MODE_ENV} requires {DEV_BOOTSTRAP_USERNAME_ENV} to name the "
            "existing development account used by the direct-dashboard bootstrap."
        )
    bind_host = os.getenv(DEV_BIND_HOST_ENV, "").strip()
    if not bind_host:
        return f"{DEV_MODE_ENV} requires an explicit loopback {DEV_BIND_HOST_ENV}."
    if not _is_loopback_host(bind_host):
        return f"{DEV_BIND_HOST_ENV} must be a loopback address."
    return None


def validate_local_development_mode() -> None:
    """Fail startup closed on unsafe writable development configuration."""
    reason = local_development_configuration_error()
    if reason:
        raise LocalDevelopmentConfigurationError(reason)


def apply_development_configuration() -> None:
    """Select the declared disposable stores when the opt-in is active.

    This is a no-op outside writable development mode. It changes only the
    current process environment, never an ``.env`` file on disk.
    """
    validate_local_development_mode()
    if not local_dev_mode_requested():
        return
    os.environ[DATABASE_URL_ENV] = _validated_dev_database_url(
        os.getenv(DEV_DATABASE_URL_ENV)
    )
    os.environ[RAG_DB_PATH_ENV] = str(
        _validated_dev_rag_path(os.getenv(DEV_RAG_DB_PATH_ENV))
    )


def development_mode_state() -> dict[str, bool]:
    """Return secret-free runtime context for health checks and the UI."""
    enabled = local_dev_mode_requested() and local_development_configuration_error() is None
    return {
        "enabled": enabled,
        "writable": enabled,
        "isolated_database": enabled,
        "isolated_rag": enabled,
        "loopback_only": enabled,
        "demo_mode": demo_mode_requested(),
        "bootstrap_available": local_dev_bootstrap_enabled(),
    }


class LoopbackHostMiddleware(BaseHTTPMiddleware):
    """Reject non-loopback Host headers while writable development is active."""

    async def dispatch(self, request: Request, call_next) -> Response:
        if local_dev_mode_requested() and not _is_loopback_host(
            host_without_port(request.headers.get("host", ""))
        ):
            return JSONResponse(status_code=403, content={"detail": HOST_REJECTION_MESSAGE})
        return await call_next(request)
