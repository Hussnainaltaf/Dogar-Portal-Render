"""Regression: OCR routes must require a real permission, not just sign-in.

Audit finding (v1.0.12 follow-up): POST /api/ocr/passport,
POST /api/ocr/translate-to-arabic and POST /api/v1/documents/ocr-validate
only required ``get_current_user``. Any signed-in account -- even one whose
role grants zero permissions -- could invoke passport OCR / translation /
document validation, bypassing the candidates:* permissions that gate every
other candidate path (and that /api/chatbot/upload already enforces).

Fix: passport scan requires candidates:create|edit; translate and
ocr-validate require candidates:view. Admins (wildcard) and staff
(candidates:view/create/edit) keep working.
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.security import hash_password
from app.db.session import SessionLocal
from app.models import User
from app.models.lookups import Role


def _make_noperm_headers(client: TestClient) -> dict:
    """Create (once per test run, unique email) a user whose role grants []."""
    db = SessionLocal()
    try:
        role = db.query(Role).filter(Role.name == "noperm_audit").first()
        if role is None:
            role = Role(name="noperm_audit", permissions="[]", description="audit: no perms")
            db.add(role)
            db.commit()
            db.refresh(role)
        email = f"noperm_{uuid.uuid4().hex[:8]}@test.local"
        password = "NoPermPass123!"
        user = User(
            name="No Perm",
            email=email,
            password_hash=hash_password(password),
            role="noperm_audit",
            is_active=True,
        )
        db.add(user)
        db.commit()
    finally:
        db.close()
    r = client.post("/api/auth/login", json={"username": email, "password": password})
    assert r.status_code == 200, f"noperm login failed: {r.status_code} {r.text}"
    # v1.0.12: the access token is delivered only via the HttpOnly cookie
    # (never in the JSON body). The shared TestClient keeps cookies, so no
    # Authorization header is needed; assert the cookie was actually set.
    assert "access_token" in r.cookies, f"login did not set access_token cookie: {r.text}"
    return {}


@pytest.fixture(scope="function")
def noperm_headers(client: TestClient) -> dict:
    return _make_noperm_headers(client)


def test_translate_forbidden_without_candidates_view(client: TestClient, noperm_headers: dict):
    r = client.post(
        "/api/ocr/translate-to-arabic",
        json={"full_name": "Ali Khan"},
        headers=noperm_headers,
    )
    assert r.status_code == 403, f"expected 403, got {r.status_code}: {r.text}"


def test_passport_scan_forbidden_without_create_or_edit(client: TestClient, noperm_headers: dict):
    r = client.post(
        "/api/ocr/passport",
        files={"file": ("passport.jpg", b"x" * 2000, "image/jpeg")},
        headers=noperm_headers,
    )
    assert r.status_code == 403, f"expected 403, got {r.status_code}: {r.text}"


def test_ocr_validate_forbidden_without_candidates_view(client: TestClient, noperm_headers: dict):
    r = client.post(
        "/api/v1/documents/ocr-validate",
        files={"file": ("doc.jpg", b"x" * 2000, "image/jpeg")},
        headers=noperm_headers,
    )
    assert r.status_code == 403, f"expected 403, got {r.status_code}: {r.text}"


def test_ocr_routes_still_require_authentication(client: TestClient):
    fresh = TestClient(client.app)
    assert fresh.post("/api/ocr/translate-to-arabic", json={"full_name": "Ali"}).status_code in (401, 403)
    assert fresh.post(
        "/api/ocr/passport",
        files={"file": ("p.jpg", b"x" * 2000, "image/jpeg")},
    ).status_code in (401, 403)


def test_translate_allowed_for_admin(client: TestClient, auth_headers: dict):
    # Bootstrap admin starts with must_change_password=True, which the auth
    # dependency blocks with 403 before any permission check. Clear it the
    # same way test_tenant_and_dtcbot_isolation does.
    db = SessionLocal()
    try:
        admin = db.query(User).filter(User.role == "admin").first()
        if admin is not None and admin.must_change_password:
            admin.must_change_password = False
            db.commit()
    finally:
        db.close()
    r = client.post(
        "/api/ocr/translate-to-arabic",
        json={"full_name": "Ali Khan"},
        headers=auth_headers,
    )
    assert r.status_code == 200, f"admin translate failed: {r.status_code} {r.text}"
    assert r.json().get("ok") is True


def test_data_entry_still_forbidden_without_perms(client: TestClient, noperm_headers: dict):
    """Route-level guard added for defense in depth (service already 403s)."""
    r = client.post(
        "/api/chatbot/data-entry",
        json={"fields": {"full_name": "Should Fail"}},
        headers=noperm_headers,
    )
    assert r.status_code == 403, f"expected 403, got {r.status_code}: {r.text}"
