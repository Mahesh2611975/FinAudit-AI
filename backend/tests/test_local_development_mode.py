"""Focused regressions for writable local development.

The integration case copies the ``app`` package into ``tmp_path`` and runs it in
a subprocess with disposable SQLite/RAG files. The real application databases,
RAG store, backups and ``.env`` files are only hashed for integrity checks.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from app import auth as auth_module
from app import local_config
from app.database import SessionLocal
from app.main import app
from app.models import ROLE_ADMIN, ROLE_LENDER, ROLE_USER, User

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
APP_SOURCE = BACKEND_ROOT / "app"
PRESERVED_FILES = (
    REPO_ROOT / "backend" / "data" / "finaudit.db",
    REPO_ROOT / "backend" / "data" / "rag" / "rag.sqlite3",
    REPO_ROOT / "backend" / ".env",
    REPO_ROOT / "frontend" / ".env",
)
PRESERVED_BACKUP_DIR = REPO_ROOT / "backend" / "data" / "backups"
TEST_SECRET = secrets.token_urlsafe(48)
PASSWORD = "DevLocalPass123!"


# ---------------------------------------------------------------------------
# Fail-closed configuration
# ---------------------------------------------------------------------------


def _safe_dev_env(monkeypatch: pytest.MonkeyPatch, *, tmp_path: Path) -> None:
    monkeypatch.setenv("FINAUDIT_ENV", "local")
    monkeypatch.setenv("FINAUDIT_LOCAL_DEMO_MODE", "false")
    monkeypatch.setenv(local_config.DEV_MODE_ENV, "true")
    monkeypatch.setenv(local_config.DEV_BIND_HOST_ENV, "127.0.0.1")
    monkeypatch.setenv(
        local_config.DEV_DATABASE_URL_ENV,
        f"sqlite:///{tmp_path / 'data' / 'dev' / 'finaudit-dev.db'}",
    )
    monkeypatch.setenv(local_config.DEV_RAG_DB_PATH_ENV, str(tmp_path / "data" / "dev" / "rag" / "rag.sqlite3"))
    monkeypatch.setenv(local_config.DEV_BOOTSTRAP_USERNAME_ENV, "dev-user")
    monkeypatch.setenv(local_config.JWT_SECRET_ENV, TEST_SECRET)


def test_writable_dev_mode_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv(local_config.DEV_MODE_ENV, raising=False)
    assert local_config.local_dev_mode_requested() is False
    assert local_config.local_development_configuration_error() is None
    assert local_config.development_mode_state()["enabled"] is False


def test_dev_mode_rejects_demo_production_and_missing_configuration(monkeypatch, tmp_path):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)

    monkeypatch.setenv("FINAUDIT_LOCAL_DEMO_MODE", "true")
    assert "mutually exclusive" in local_config.local_development_configuration_error()
    monkeypatch.setenv("FINAUDIT_LOCAL_DEMO_MODE", "false")

    monkeypatch.setenv("FINAUDIT_ENV", "production")
    assert "production-like" in local_config.local_development_configuration_error()
    monkeypatch.setenv("FINAUDIT_ENV", "local")

    monkeypatch.delenv(local_config.DEV_DATABASE_URL_ENV)
    assert local_config.DEV_DATABASE_URL_ENV in local_config.local_development_configuration_error()
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)

    monkeypatch.delenv(local_config.DEV_RAG_DB_PATH_ENV)
    assert local_config.DEV_RAG_DB_PATH_ENV in local_config.local_development_configuration_error()
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)

    monkeypatch.delenv(local_config.JWT_SECRET_ENV)
    assert local_config.JWT_SECRET_ENV in local_config.local_development_configuration_error()
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)

    monkeypatch.setenv(local_config.DEV_BIND_HOST_ENV, "0.0.0.0")
    assert "loopback" in local_config.local_development_configuration_error()
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)

    monkeypatch.delenv(local_config.DEV_BIND_HOST_ENV)
    assert local_config.DEV_BIND_HOST_ENV in local_config.local_development_configuration_error()
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)

    monkeypatch.delenv(local_config.DEV_BOOTSTRAP_USERNAME_ENV)
    assert local_config.DEV_BOOTSTRAP_USERNAME_ENV in local_config.local_development_configuration_error()
    assert local_config.development_mode_state()["bootstrap_available"] is False
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)

    assert local_config.local_development_configuration_error() is None
    assert local_config.development_mode_state()["bootstrap_available"] is True
    local_config.validate_local_development_mode()


def test_dev_mode_refuses_preserved_paths_and_non_sqlite_targets(monkeypatch, tmp_path):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    monkeypatch.setenv(
        local_config.DEV_DATABASE_URL_ENV,
        f"sqlite:///{local_config.PRESERVED_DATABASE_PATH}",
    )
    assert "preserved application data" in local_config.local_development_configuration_error()

    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    monkeypatch.setenv(
        local_config.DEV_DATABASE_URL_ENV,
        "postgresql://user:password@db.example.test/finaudit",
    )
    reason = local_config.local_development_configuration_error()
    assert reason is not None and "SQLite" in reason

    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    monkeypatch.setenv(local_config.DEV_RAG_DB_PATH_ENV, str(local_config.PRESERVED_RAG_PATH))
    assert "preserved RAG" in local_config.local_development_configuration_error()


def test_non_loopback_host_is_rejected_in_dev_mode(monkeypatch, tmp_path):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    # Clear the global conftest auth override; this probe only uses /api/health.
    app.dependency_overrides.pop(auth_module.get_current_active_user, None)
    try:
        with TestClient(app, base_url="http://127.0.0.1") as client:
            denied = client.get("/api/health", headers={"Host": "example.com"})
            allowed = client.get("/api/health", headers={"Host": "127.0.0.1:8000"})
        assert denied.status_code == 403
        assert denied.json()["detail"] == local_config.HOST_REJECTION_MESSAGE
        assert allowed.status_code == 200
        assert allowed.json()["local_development"]["enabled"] is True
    finally:
        app.dependency_overrides.pop(auth_module.get_current_active_user, None)


def test_dev_user_cli_defaults_username_from_bootstrap_config(monkeypatch, tmp_path):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    from app.create_dev_user import _parse_args

    expected = f"cli-default-{secrets.token_hex(4)}"
    monkeypatch.setenv(local_config.DEV_BOOTSTRAP_USERNAME_ENV, expected)
    args = _parse_args(["--email", f"{expected}@example.test"])
    assert args.username == expected


def test_dev_user_provisioning_is_always_non_admin(monkeypatch, tmp_path):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    from app.create_dev_user import provision_dev_user

    username = f"dev-only-{secrets.token_hex(4)}"
    result = provision_dev_user(
        username=username,
        email=f"{username}@example.test",
        password=PASSWORD,
    )
    assert result["role"] == "user"
    assert result["is_admin"] is False
    assert result["is_active"] is True

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.username == username).one()
        assert user.role == "user"
        assert user.is_provisioned is True
        assert user.hashed_password != PASSWORD
        db.delete(user)
        db.commit()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Direct-dashboard bootstrap
# ---------------------------------------------------------------------------


def _bootstrap_request(host: str) -> Request:
    return Request({
        "type": "http",
        "method": "POST",
        "path": "/api/auth/local-dev/bootstrap",
        "headers": [(b"host", host.encode())],
        "query_string": b"",
        "scheme": "http",
        "server": ("testserver", 80),
    })


def test_bootstrap_is_unavailable_outside_writable_dev(monkeypatch, real_auth):
    monkeypatch.setenv("FINAUDIT_ENV", "local")
    monkeypatch.setenv("FINAUDIT_LOCAL_DEMO_MODE", "false")
    monkeypatch.setenv(local_config.DEV_MODE_ENV, "false")

    with TestClient(app, base_url="http://127.0.0.1") as client:
        denied = client.post("/api/auth/local-dev/bootstrap")
    assert denied.status_code == 403
    assert denied.json()["detail"] == local_config.BOOTSTRAP_UNAVAILABLE_MESSAGE

    monkeypatch.setenv("FINAUDIT_LOCAL_DEMO_MODE", "true")
    monkeypatch.setenv("FINAUDIT_DEMO_BIND_HOST", "127.0.0.1")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        denied = client.post("/api/auth/local-dev/bootstrap")
    assert denied.status_code == 403
    assert denied.json()["detail"] == local_config.BOOTSTRAP_UNAVAILABLE_MESSAGE


def test_bootstrap_is_unavailable_in_production_and_from_remote_host(monkeypatch, tmp_path, real_auth):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    monkeypatch.setenv("FINAUDIT_ENV", "production")
    db = SessionLocal()
    try:
        with pytest.raises(HTTPException) as production_denied:
            auth_module.local_dev_bootstrap(_bootstrap_request("127.0.0.1"), db)
    finally:
        db.close()
    assert production_denied.value.status_code == 403
    assert production_denied.value.detail == local_config.BOOTSTRAP_UNAVAILABLE_MESSAGE

    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    db = SessionLocal()
    try:
        with pytest.raises(HTTPException) as remote_denied:
            auth_module.local_dev_bootstrap(_bootstrap_request("evil.example"), db)
    finally:
        db.close()
    assert remote_denied.value.status_code == 403
    assert remote_denied.value.detail == local_config.BOOTSTRAP_UNAVAILABLE_MESSAGE


def test_bootstrap_issues_normal_jwt_with_the_users_permissions(monkeypatch, tmp_path, real_auth):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    from app.create_dev_user import provision_dev_user

    username = f"dev-boot-{secrets.token_hex(4)}"
    monkeypatch.setenv(local_config.DEV_BOOTSTRAP_USERNAME_ENV, username)
    created = provision_dev_user(
        username=username,
        email=f"{username}@example.test",
        password=PASSWORD,
    )

    try:
        with TestClient(app, base_url="http://127.0.0.1") as client:
            response = client.post(
                "/api/auth/local-dev/bootstrap",
                # Caller-supplied identity/role material is ignored.
                json={"username": "admin", "role": "admin", "password": "irrelevant"},
            )
            assert response.status_code == 200, response.text
            data = response.json()
            claims = auth_module.decode_access_token(data["access_token"])
            assert claims["type"] == "access"
            assert not claims.get("demo")
            assert claims["sub"] == str(created["id"])
            assert claims["role"] == ROLE_USER

            headers = {"Authorization": f"Bearer {data['access_token']}"}
            me = client.get("/api/auth/me", headers=headers)
            assert me.status_code == 200, me.text
            body = me.json()
            assert body["username"] == username
            assert body["role"] == ROLE_USER
            assert body["is_demo"] is False
            assert "users:write" not in body["permissions"]
            assert client.get("/api/transactions", headers=headers).status_code == 200
    finally:
        db = SessionLocal()
        try:
            user = db.query(User).filter(User.username == username).first()
            if user:
                db.delete(user)
                db.commit()
        finally:
            db.close()


def test_bootstrap_rejects_inactive_unprovisioned_and_admin_users(monkeypatch, tmp_path, real_auth):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    suffix = secrets.token_hex(4)
    variants = (
        (f"inactive-{suffix}", ROLE_USER, False, True),
        (f"unprovisioned-{suffix}", ROLE_USER, True, False),
        (f"admin-{suffix}", ROLE_ADMIN, True, True),
    )
    db = SessionLocal()
    try:
        for username, role, is_active, is_provisioned in variants:
            db.add(User(
                username=username,
                email=f"{username}@example.test",
                full_name="Bootstrap Target",
                hashed_password=auth_module.hash_password(PASSWORD),
                role=role,
                is_active=is_active,
                is_provisioned=is_provisioned,
            ))
        db.commit()
    finally:
        db.close()

    try:
        for username, _role, _is_active, _is_provisioned in variants:
            monkeypatch.setenv(local_config.DEV_BOOTSTRAP_USERNAME_ENV, username)
            with TestClient(app, base_url="http://127.0.0.1") as client:
                denied = client.post("/api/auth/local-dev/bootstrap")
            assert denied.status_code == 403
            assert denied.json()["detail"] == local_config.BOOTSTRAP_UNAVAILABLE_MESSAGE
    finally:
        db = SessionLocal()
        try:
            for username, *_ in variants:
                user = db.query(User).filter(User.username == username).first()
                if user:
                    db.delete(user)
            db.commit()
        finally:
            db.close()


# ---------------------------------------------------------------------------
# Runtime security denials
# ---------------------------------------------------------------------------


@pytest.fixture
def real_auth():
    app.dependency_overrides.pop(auth_module.get_current_active_user, None)
    yield
    app.dependency_overrides.pop(auth_module.get_current_active_user, None)


def test_demo_principal_cannot_import_csv(monkeypatch, real_auth):
    monkeypatch.setenv("FINAUDIT_LOCAL_DEMO_MODE", "true")
    monkeypatch.setenv("FINAUDIT_DEMO_BIND_HOST", "127.0.0.1")
    monkeypatch.setenv(local_config.DEV_MODE_ENV, "false")
    assert auth_module.demo_mode_enabled() is True

    with TestClient(app, base_url="http://127.0.0.1") as client:
        bootstrap = client.post("/api/auth/local-dev/bootstrap")
        assert bootstrap.status_code == 403
        assert bootstrap.json()["detail"] == local_config.BOOTSTRAP_UNAVAILABLE_MESSAGE

        session = client.post("/api/auth/demo/session")
        assert session.status_code == 200
        session_user = session.json()["user"]
        assert session_user["username"] == auth_module.DEMO_USERNAME
        assert session_user["is_demo"] is True
        headers = {"Authorization": f"Bearer {session.json()['access_token']}"}
        response = client.post(
            "/api/audits",
            headers=headers,
            files={"files": ("demo.csv", b"date,amount\n2026-01-01,10\n", "text/csv")},
        )
    assert response.status_code == 403
    assert response.json()["detail"] == "Local demo mode is read-only."


def test_unauthenticated_import_is_denied(real_auth):
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.post(
            "/api/audits",
            files={"files": ("anon.csv", b"date,amount\n2026-01-01,10\n", "text/csv")},
        )
    assert response.status_code == 401


def test_unauthorized_role_cannot_import_csv(real_auth):
    username = f"lender-only-{secrets.token_hex(4)}"
    db = SessionLocal()
    try:
        user = User(
            username=username,
            email=f"{username}@example.test",
            full_name="Lender Only",
            hashed_password=auth_module.hash_password(PASSWORD),
            role=ROLE_LENDER,
            is_active=True,
            is_provisioned=True,
        )
        db.add(user)
        db.commit()
    finally:
        db.close()

    with TestClient(app, base_url="http://127.0.0.1") as client:
        login = client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        response = client.post(
            "/api/audits",
            headers=headers,
            files={"files": ("lender.csv", b"date,amount\n2026-01-01,10\n", "text/csv")},
        )
    assert response.status_code == 403
    assert response.json()["detail"] == "Insufficient permissions."


# ---------------------------------------------------------------------------
# Isolated end-to-end subprocess
# ---------------------------------------------------------------------------

INTEGRATION_SCRIPT = r'''
import json
import os

# Capture the ambient values before importing app.database; development mode
# deliberately replaces these process variables with the declared dev paths.
ambient_db_raw = os.environ["FINAUDIT_DATABASE_URL"]
ambient_rag_raw = os.environ["FINAUDIT_RAG_DB_PATH"]

from fastapi.testclient import TestClient

from app.database import engine
from app.vector_store import resolve_rag_db_path

dev_db = os.path.abspath(os.environ["FINAUDIT_DEV_DATABASE_URL"].split("sqlite:///", 1)[1])
ambient_db = os.path.abspath(ambient_db_raw.split("sqlite:///", 1)[1])
dev_rag = os.path.abspath(os.environ["FINAUDIT_DEV_RAG_DB_PATH"])
ambient_rag = os.path.abspath(ambient_rag_raw)
assert dev_db != ambient_db
assert os.path.abspath(engine.url.database) == dev_db
assert os.environ["FINAUDIT_DATABASE_URL"] != ambient_db_raw
assert str(resolve_rag_db_path()) == dev_rag
assert os.environ["FINAUDIT_RAG_DB_PATH"] != ambient_rag_raw

from app.auth import decode_access_token
from app.init_dev_db import initialize_dev_database
from app.migrate_rag import main as migrate_rag_main
from app.create_dev_user import provision_dev_user

assert initialize_dev_database()["status"] in {"current", "initialized"}
assert migrate_rag_main(["--init", "--db-path", dev_rag, "--no-backup", "--json"]) == 0
assert migrate_rag_main(["--apply", "--db-path", dev_rag, "--no-backup", "--json"]) == 0

user_a = provision_dev_user(
    username="dev-writer", email="dev-writer@example.test", password="DevLocalPass123!"
)
user_b = provision_dev_user(
    username="dev-other", email="dev-other@example.test", password="DevLocalPass123!"
)
assert user_a["role"] == "user" and user_b["role"] == "user"
assert user_a["is_admin"] is False and user_b["is_admin"] is False

from app.main import app

txn_csv = (
    "transaction_id,date,description,vendor,amount,direction,currency\n"
    "TXN-DEV-1,2026-01-15,Office supplies,Acme Supplies,-1250.50,debit,INR\n"
    "TXN-DEV-2,2026-01-16,Client receipt,Client One,4200.00,credit,INR\n"
)
bad_csv = "foo,bar\n1,2\n"
vendor_csv = (
    "vendor_name,vendor_code,currency,email\n"
    "Acme Supplies,ACME-1,INR,acme@example.test\n"
)
bank_csv = (
    "date,amount,reference,description,currency\n"
    "2026-01-15,-1250.50,TXN-DEV-1,Office supplies,INR\n"
)
ledger_csv = bank_csv
document_text = "Zephyr anchor evidence appears only in this development document.\n"

summary = {}
with TestClient(app, base_url="http://127.0.0.1") as client:
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["local_development"]["enabled"] is True
    assert health.json()["local_development"]["demo_mode"] is False
    assert health.json()["local_development"]["bootstrap_available"] is True
    assert client.get("/api/health", headers={"Host": "evil.example"}).status_code == 403
    assert client.post("/api/auth/demo/session").status_code == 403
    assert client.post(
        "/api/auth/local-dev/bootstrap", headers={"Host": "evil.example"}
    ).status_code == 403

    summary["unauthenticated_import_status"] = client.post(
        "/api/audits",
        files={"files": ("anon.csv", txn_csv.encode(), "text/csv")},
    ).status_code
    assert summary["unauthenticated_import_status"] == 401

    def login(username):
        response = client.post(
            "/api/auth/login",
            json={"username": username, "password": "DevLocalPass123!"},
        )
        assert response.status_code == 200, response.text
        return {"Authorization": "Bearer " + response.json()["access_token"]}

    bootstrap = client.post("/api/auth/local-dev/bootstrap")
    assert bootstrap.status_code == 200, bootstrap.text
    bootstrap_body = bootstrap.json()
    claims = decode_access_token(bootstrap_body["access_token"])
    assert claims["sub"] == str(user_a["id"])
    assert claims["role"] == "user"
    assert claims["type"] == "access" and not claims.get("demo")
    headers_a = {"Authorization": "Bearer " + bootstrap_body["access_token"]}
    headers_b = login("dev-other")
    me = client.get("/api/auth/me", headers=headers_a).json()
    assert me["username"] == "dev-writer"
    assert me["role"] == "user"
    assert me["is_demo"] is False
    for admin_only in ("users:write", "settings:write", "risk:review", "invoice:review"):
        assert admin_only not in me["permissions"]

    bad_preview = client.post(
        "/api/transactions/preview",
        headers=headers_a,
        files={"file": ("bad.csv", bad_csv.encode(), "text/csv")},
    )
    assert bad_preview.status_code == 200
    assert bad_preview.json()["valid"] is False
    assert bad_preview.json()["errors"]
    assert client.post(
        "/api/audits",
        headers=headers_a,
        files={"files": ("bad.csv", bad_csv.encode(), "text/csv")},
    ).status_code == 422

    imported = client.post(
        "/api/audits",
        headers=headers_a,
        files={"files": ("dev-transactions.csv", txn_csv.encode(), "text/csv")},
        data={"skip_duplicates": "true"},
    )
    assert imported.status_code == 200, imported.text
    imported_body = imported.json()
    assert imported_body["row_count"] == 2
    summary["transaction_row_count"] = imported_body["row_count"]

    duplicate = client.post(
        "/api/audits",
        headers=headers_a,
        files={"files": ("dev-transactions.csv", txn_csv.encode(), "text/csv")},
        data={"skip_duplicates": "true"},
    )
    assert duplicate.status_code == 200
    summary["skipped_duplicates"] = duplicate.json()["skipped_duplicates"]
    assert summary["skipped_duplicates"] >= 1

    transactions = client.get("/api/transactions", headers=headers_a).json()
    assert transactions["total"] == 2
    provenance = [item for item in transactions["items"] if item["transaction_id"] == "TXN-DEV-1"]
    assert provenance and provenance[0]["source_file"] == "dev-transactions.csv"
    # Existing normalizer records a 1-based data-row index (header excluded).
    assert provenance[0]["source_row"] == 1
    summary["source_file"] = provenance[0]["source_file"]
    summary["source_row"] = provenance[0]["source_row"]

    other_transactions = client.get("/api/transactions", headers=headers_b).json()
    assert other_transactions["total"] == 0
    assert client.get(
        "/api/transactions/TXN-DEV-1", headers=headers_b
    ).status_code == 404

    vendor_import = client.post(
        "/api/vendors/import",
        headers=headers_a,
        files={"file": ("dev-vendors.csv", vendor_csv.encode(), "text/csv")},
    )
    assert vendor_import.status_code == 200, vendor_import.text
    summary["vendor_created"] = vendor_import.json()["created"]
    assert summary["vendor_created"] == 1
    vendor_reimport = client.post(
        "/api/vendors/import",
        headers=headers_a,
        files={"file": ("dev-vendors.csv", vendor_csv.encode(), "text/csv")},
    )
    assert vendor_reimport.status_code == 200, vendor_reimport.text
    summary["vendor_duplicate_created"] = vendor_reimport.json()["created"]
    summary["vendor_duplicate_updated"] = vendor_reimport.json()["updated"]
    assert summary["vendor_duplicate_created"] == 0
    assert summary["vendor_duplicate_updated"] == 1
    vendors = client.get("/api/vendors", headers=headers_a).json()
    assert [v for v in vendors if v["vendor_code"] == "ACME-1"]

    recon = client.post(
        "/api/reconciliations",
        headers=headers_a,
        files={
            "bank_file": ("bank.csv", bank_csv.encode(), "text/csv"),
            "ledger_file": ("ledger.csv", ledger_csv.encode(), "text/csv"),
        },
    )
    assert recon.status_code == 200, recon.text
    summary["reconciliation_id"] = recon.json()["id"]
    assert recon.json()["summary"]["result_count"] >= 1

    risk = client.post("/api/risk/analyze", headers=headers_a, json={})
    assert risk.status_code == 200, risk.text
    summary["risk_transaction_count"] = risk.json()["transaction_count"]
    assert summary["risk_transaction_count"] >= 1

    ingest = client.post(
        "/api/documents/ingest",
        headers=headers_a,
        files={"files": ("zephyr-evidence.txt", document_text.encode(), "text/plain")},
    )
    assert ingest.status_code == 200, ingest.text
    summary["rag_document_status"] = ingest.json()["results"][0]["status"]

    docs_a = client.get("/api/documents", headers=headers_a).json()
    assert any(d["source_filename"] == "zephyr-evidence.txt" for d in docs_a["documents"])
    docs_b = client.get("/api/documents", headers=headers_b).json()
    assert all(d["source_filename"] != "zephyr-evidence.txt" for d in docs_b["documents"])

    retrieval_a = client.post(
        "/api/documents/retrieval-test",
        headers=headers_a,
        json={"query": "zephyr", "top_k": 5},
    )
    assert retrieval_a.status_code == 200, retrieval_a.text
    retrieval_b = client.post(
        "/api/documents/retrieval-test",
        headers=headers_b,
        json={"query": "zephyr", "top_k": 5},
    )
    assert retrieval_b.status_code == 200, retrieval_b.text
    assert "zephyr-evidence.txt" not in json.dumps(retrieval_b.json())

    scope_attack = client.post(
        "/api/documents/retrieval-test",
        headers=headers_a,
        json={"query": "zephyr", "owner_user_id": user_b["id"]},
    )
    assert scope_attack.status_code == 400

print(json.dumps(summary, sort_keys=True))
'''


def _isolated_app(tmp_path: Path) -> Path:
    target = tmp_path / "app"
    shutil.copytree(
        APP_SOURCE,
        target,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    return target


def _env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.update(
        {
            "FINAUDIT_ENV": "local",
            "FINAUDIT_LOCAL_DEMO_MODE": "false",
            local_config.DEV_MODE_ENV: "true",
            local_config.DEV_BIND_HOST_ENV: "127.0.0.1",
            local_config.DEV_DATABASE_URL_ENV: f"sqlite:///{tmp_path / 'data' / 'dev' / 'finaudit-dev.db'}",
            local_config.DEV_RAG_DB_PATH_ENV: str(tmp_path / "data" / "dev" / "rag" / "rag.sqlite3"),
            local_config.DEV_BOOTSTRAP_USERNAME_ENV: "dev-writer",
            local_config.JWT_SECRET_ENV: TEST_SECRET,
            # Ambient values point at different disposable files; the app must
            # replace them with the declared development paths.
            "FINAUDIT_DATABASE_URL": f"sqlite:///{tmp_path / 'ambient.db'}",
            "FINAUDIT_RAG_DB_PATH": str(tmp_path / "ambient-rag.sqlite3"),
        }
    )
    env.update(overrides)
    return env


def _run(isolated_app: Path, env: dict[str, str], code: str) -> subprocess.CompletedProcess[str]:
    # ``isolated_app`` is the copied package directory; its parent is the
    # import root, matching the other subprocess safety tests.
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=isolated_app.parent,
        env=env,
        capture_output=True,
        text=True,
    )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _integrity_snapshot() -> dict[str, str]:
    snapshot = {str(path): _sha256(path) for path in PRESERVED_FILES if path.exists()}
    if PRESERVED_BACKUP_DIR.exists():
        for path in sorted(PRESERVED_BACKUP_DIR.rglob("*")):
            if path.is_file():
                snapshot[str(path)] = _sha256(path)
    return snapshot


def test_production_and_non_loopback_startup_fail_closed(tmp_path):
    isolated = _isolated_app(tmp_path / "config")
    production = _run(
        isolated,
        _env(isolated, FINAUDIT_ENV="production"),
        "import app.main",
    )
    assert production.returncode != 0
    assert "production-like" in production.stderr

    remote = _run(
        isolated,
        _env(isolated, FINAUDIT_DEV_BIND_HOST="0.0.0.0"),
        "import app.main",
    )
    assert remote.returncode != 0
    assert "loopback" in remote.stderr


def test_writable_development_end_to_end_with_isolated_database(tmp_path):
    before = _integrity_snapshot()
    isolated = _isolated_app(tmp_path / "e2e")
    result = _run(isolated, _env(isolated), INTEGRATION_SCRIPT)
    after = _integrity_snapshot()

    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads(result.stdout.strip().splitlines()[-1])
    assert summary["unauthenticated_import_status"] == 401
    assert summary["transaction_row_count"] == 2
    assert summary["skipped_duplicates"] >= 1
    assert summary["source_file"] == "dev-transactions.csv"
    assert summary["source_row"] == 1
    assert summary["vendor_created"] == 1
    assert summary["vendor_duplicate_created"] == 0
    assert summary["vendor_duplicate_updated"] == 1
    assert summary["risk_transaction_count"] >= 1
    assert before == after

# ---------------------------------------------------------------------------
# Strict disposable-path validation (no real database is created/initialized)
# ---------------------------------------------------------------------------


def test_approved_development_database_path_accepted(monkeypatch, tmp_path):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    approved = local_config._approved_dev_database_path()
    monkeypatch.setenv(local_config.DEV_DATABASE_URL_ENV, f"sqlite:///{approved}")
    assert local_config.local_development_configuration_error() is None
    assert local_config._validated_dev_database_url(f"sqlite:///{approved}").endswith("finaudit-dev.db")


def test_approved_development_rag_path_accepted(monkeypatch, tmp_path):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    approved = local_config._approved_dev_rag_path()
    monkeypatch.setenv(local_config.DEV_RAG_DB_PATH_ENV, str(approved))
    assert local_config.local_development_configuration_error() is None
    assert local_config._validated_dev_rag_path(str(approved)).name == "rag.sqlite3"


def test_preserved_application_database_rejected(monkeypatch, tmp_path):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    monkeypatch.setenv(local_config.DEV_DATABASE_URL_ENV, f"sqlite:///{local_config.PRESERVED_DATABASE_PATH}")
    assert local_config.local_development_configuration_error() is not None
    with pytest.raises(local_config.LocalDevelopmentConfigurationError):
        local_config._validated_dev_database_url(f"sqlite:///{local_config.PRESERVED_DATABASE_PATH}")


def test_preserved_rag_database_rejected(monkeypatch, tmp_path):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    monkeypatch.setenv(local_config.DEV_RAG_DB_PATH_ENV, str(local_config.PRESERVED_RAG_PATH))
    assert local_config.local_development_configuration_error() is not None
    with pytest.raises(local_config.LocalDevelopmentConfigurationError):
        local_config._validated_dev_rag_path(str(local_config.PRESERVED_RAG_PATH))


def test_arbitrary_nested_path_rejected(monkeypatch, tmp_path):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    approved = local_config._approved_dev_database_path()
    nested = approved.parent / "nested" / "deeper" / "finaudit-dev.db"
    monkeypatch.setenv(local_config.DEV_DATABASE_URL_ENV, f"sqlite:///{nested}")
    assert local_config.local_development_configuration_error() is not None
    with pytest.raises(local_config.LocalDevelopmentConfigurationError):
        local_config._validated_dev_database_url(f"sqlite:///{nested}")
    # arbitrary nested under backend/data must not be permitted
    under_data = local_config.PRESERVED_DATA_DIR / "nested" / "x.db"
    with pytest.raises(local_config.LocalDevelopmentConfigurationError):
        local_config._validated_dev_database_url(f"sqlite:///{under_data}")


def test_backup_path_rejected(monkeypatch, tmp_path):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    backup = local_config.PRESERVED_BACKUPS_DIR / "finaudit-dev.db"
    monkeypatch.setenv(local_config.DEV_DATABASE_URL_ENV, f"sqlite:///{backup}")
    assert local_config.local_development_configuration_error() is not None
    with pytest.raises(local_config.LocalDevelopmentConfigurationError):
        local_config._validated_dev_database_url(f"sqlite:///{backup}")
    with pytest.raises(local_config.LocalDevelopmentConfigurationError):
        local_config._validated_dev_rag_path(str(local_config.PRESERVED_BACKUPS_DIR / "rag.sqlite3"))


def test_path_traversal_rejected(monkeypatch, tmp_path):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    approved = local_config._approved_dev_database_path()
    traversal = f"sqlite:///{approved}/../x.db"
    assert local_config.local_development_configuration_error() is None
    with pytest.raises(local_config.LocalDevelopmentConfigurationError):
        local_config._validated_dev_database_url(traversal)
    monkeypatch.setenv(local_config.DEV_DATABASE_URL_ENV, traversal)
    assert local_config.local_development_configuration_error() is not None


def test_symlink_escape_rejected(monkeypatch, tmp_path):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    link = tmp_path / "escape.db"
    try:
        link.symlink_to(local_config.PRESERVED_DATABASE_PATH)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not supported on this platform")
    with pytest.raises(local_config.LocalDevelopmentConfigurationError):
        local_config._validated_dev_database_url(f"sqlite:///{link}")


def test_temporary_isolated_repository_compatibility(monkeypatch, tmp_path):
    _safe_dev_env(monkeypatch, tmp_path=tmp_path)
    iso_root = tmp_path / "isolated-repo"
    db = iso_root / "data" / "dev" / "finaudit-dev.db"
    rag = iso_root / "data" / "dev" / "rag" / "rag.sqlite3"
    monkeypatch.setenv(local_config.DEV_DATABASE_URL_ENV, f"sqlite:///{db}")
    monkeypatch.setenv(local_config.DEV_RAG_DB_PATH_ENV, str(rag))
    # no real application database is created; validation only resolves/compares
    assert local_config.local_development_configuration_error() is None
    assert not db.exists() and not rag.exists()
