"""Regression: POST /users/me/photo stored /static/uploads/avatars/<file>
but UserOut's photo validator rejected that path, so the endpoint 500'd
on response serialization after committing."""
import io

from PIL import Image


def _auth(client):
    r = client.post("/api/auth/login", json={
        "username": "admin@test.local", "password": "TestAdminPass123!"})
    assert r.status_code == 200, r.text
    token = r.json().get("access_token")
    return {"Authorization": f"Bearer {token}"} if token else {}


def test_upload_my_photo_returns_200(client):
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buf, format="JPEG")
    r = client.post(
        "/api/users/me/photo",
        files={"file": ("avatar.jpg", buf.getvalue(), "image/jpeg")},
        headers=_auth(client),
    )
    assert r.status_code == 200, r.text
    assert r.json()["photo"].startswith("/static/uploads/avatars/")
