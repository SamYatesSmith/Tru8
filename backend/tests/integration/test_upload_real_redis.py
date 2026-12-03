"""The signed-in upload against REAL Redis (B1b T18; issues log #25).

tests/unit/test_p0_upload_contract.py replaces Redis with an in-memory fake, so
`register_upload`'s real client was never exercised. This runs the same
signed-in upload through `main.app` (request guard + auth-first route) and
reads the ownership record back from Redis itself.
"""

import io

import pytest
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from PIL import Image

import main
from app.core.auth import get_current_user
from app.core.config import settings
from app.core.rate_limit import limiter
from app.services import upload_ownership
from app.services.storage import LocalStorageBackend, storage_service

USER = {"id": "user_b1b_real_redis", "email": "b1b-redis@example.com"}


async def _redis_or_skip():
    client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        await client.ping()
    except Exception:
        await client.aclose()
        pytest.skip("Real-Redis upload test requires Redis at REDIS_URL")
    return client


async def test_signed_in_upload_registers_ownership_in_real_redis(
    tmp_path, monkeypatch
):
    client = await _redis_or_skip()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(storage_service, "_backend", LocalStorageBackend())
    limiter.reset()

    async def _user():
        return USER

    main.app.dependency_overrides[get_current_user] = _user
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (0, 90, 40)).save(buf, format="PNG")
    file_path = None
    try:
        async with AsyncClient(
            transport=ASGITransport(app=main.app), base_url="http://test"
        ) as c:
            resp = await c.post(
                "/api/v1/checks/upload",
                files={"file": ("real.png", buf.getvalue(), "image/png")},
                headers={"Authorization": "Bearer x"},
            )
        assert resp.status_code == 200, resp.text
        file_path = resp.json()["filePath"]
        assert await client.get(upload_ownership._key(file_path)) == USER["id"]
        assert await upload_ownership.is_owned_by(file_path, USER["id"])
        assert not await upload_ownership.is_owned_by(file_path, "someone_else")
    finally:
        main.app.dependency_overrides.pop(get_current_user, None)
        limiter.reset()
        if file_path:
            await client.delete(upload_ownership._key(file_path))
        await client.aclose()
