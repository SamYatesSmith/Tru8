"""The /checks/upload contract, through the real app (P0.3).

Guards B1b (a pre-auth upload guard + body cap will sit in front of this
route) and B4 (FastAPI/Starlette move; a missing bearer becomes 401, not 403).
Pins today's behaviour through ``main.app`` so a framework or middleware change
that breaks uploads fails here, not in the dashboard.

The signed-in cases override ``get_current_user`` AND send an ``Authorization``
header: B1b's guard rejects a request with no header before auth runs, so a
test that relied on the override alone would fail for the wrong reason.

No network: local storage in a temp dir, the Redis ownership record replaced by
an in-memory stand-in (the same seam tests/unit/test_upload_ownership.py uses).
"""

import io
import os

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

import main
from app.core.auth import get_current_user
from app.core.rate_limit import limiter
from app.services import upload_ownership
from app.services.storage import LocalStorageBackend, storage_service

USER = {"id": "user_p0_upload", "email": "p0-upload@example.com"}
AUTH = {"Authorization": "Bearer x"}


class _FakeRedis:
    def __init__(self, store):
        self.store = store

    async def setex(self, key, ttl, value):
        self.store[key] = (ttl, value)

    async def get(self, key):
        item = self.store.get(key)
        return item[1] if item else None

    async def aclose(self):
        pass


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 30, 30)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def upload_env(tmp_path, monkeypatch):
    """Local storage rooted in tmp, in-memory ownership record, fresh limits."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(storage_service, "_backend", LocalStorageBackend())
    store = {}
    monkeypatch.setattr(upload_ownership, "_redis", lambda: _FakeRedis(store))
    limiter.reset()
    yield store
    limiter.reset()
    main.app.dependency_overrides.pop(get_current_user, None)


def _signed_in():
    async def _user():
        return USER

    main.app.dependency_overrides[get_current_user] = _user


async def _post(files, headers=None):
    async with AsyncClient(
        transport=ASGITransport(app=main.app), base_url="http://test"
    ) as client:
        return await client.post(
            "/api/v1/checks/upload", files=files, headers=headers or {}
        )


async def test_signed_in_png_is_accepted(upload_env, tmp_path):
    """B1b/B4: an authorised PNG upload is stored and registered to its owner."""
    _signed_in()
    data = _png_bytes()
    resp = await _post({"file": ("photo.png", data, "image/png")}, AUTH)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"success", "filePath", "filename", "contentType", "size"}
    assert body["success"] is True
    assert body["filename"] == "photo.png"
    assert body["contentType"] == "image/png"
    assert body["size"] == len(data)

    # Stored locally under uploads/, with the extension kept.
    stored = tmp_path / body["filePath"]
    assert os.path.dirname(body["filePath"]) == "uploads"
    assert body["filePath"].endswith(".png")
    assert stored.read_bytes() == data

    # Ownership recorded for this user (fail-closed check creation reads it).
    assert [v for _, v in upload_env.values()] == [USER["id"]]
    assert await upload_ownership.is_owned_by(body["filePath"], USER["id"])


async def test_unauthenticated_upload_is_rejected(upload_env, tmp_path):
    """B1b: no bearer -> 401 from the request guard, before the body is read
    (HTTPBearer's 403 is never reached on this route; B4 moves the rest)."""
    resp = await _post({"file": ("photo.png", _png_bytes(), "image/png")})

    assert resp.status_code == 401, resp.text
    assert upload_env == {}  # nothing registered
    assert not (tmp_path / "uploads").exists() or not any(
        (tmp_path / "uploads").iterdir()
    )


async def test_signed_in_upload_without_a_file_field_is_422(upload_env):
    """B1b (pinned before the route change): no `file` part -> today's 422
    envelope, naming the field. The route stops declaring File(...) in B1b and
    must keep this exact response."""
    _signed_in()
    resp = await _post({"other": ("x.txt", b"x", "text/plain")}, AUTH)

    assert resp.status_code == 422, resp.text
    error = resp.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert error["status"] == 422
    assert error["message"] == "Request validation failed"
    assert error["details"] == {
        "fields": [
            {"field": "body.file", "message": "Field required", "type": "missing"}
        ]
    }
    assert upload_env == {}


async def test_upload_over_six_megabytes_is_413(upload_env, tmp_path):
    """B1b: a body over the 6 MB limit is refused with 413 and nothing stored.
    (B1b adds a 7 MB stream cap in front; the route's own 6 MB check stays.)"""
    _signed_in()
    too_big = b"\x89PNG\r\n\x1a\n" + b"\0" * (6 * 1024 * 1024 + 1)
    resp = await _post({"file": ("big.png", too_big, "image/png")}, AUTH)

    assert resp.status_code == 413, resp.text
    assert upload_env == {}
    assert not (tmp_path / "uploads").exists() or not any(
        (tmp_path / "uploads").iterdir()
    )
