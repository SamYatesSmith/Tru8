"""A JSON body sent with NO Content-Type header is accepted today (P0.3).

Guards B4 ``strict_content_type``: FastAPI 0.132 starts rejecting JSON bodies
that do not declare ``application/json``. The plan sets
``strict_content_type=False`` on the app at first, so third-party agent callers
that omit the header are not broken silently. This test goes through
``main.app`` (where that setting lives) and fails the day it is forgotten.

Endpoint: the public ``POST /api/v1/waitlist`` (no auth to stub), with the
founder notification email patched out.
"""

import json
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

import main
from app.core.rate_limit import limiter


@pytest.fixture(autouse=True)
def _fresh_limits():
    limiter.reset()  # /waitlist is 5/minute per caller
    yield
    limiter.reset()


async def test_json_body_without_content_type_is_accepted():
    """B4: JSON with no Content-Type -> 200 and the body is parsed."""
    body = json.dumps({"email": "p0-waitlist@example.com", "source": "pricing"})
    sent = {}

    async def _record(request):
        sent["content-type"] = request.headers.get("content-type")

    with patch("app.api.v1.feedback._send_feedback_email", return_value=True) as mail:
        async with AsyncClient(
            transport=ASGITransport(app=main.app),
            base_url="http://test",
            event_hooks={"request": [_record]},
        ) as client:
            resp = await client.post("/api/v1/waitlist", content=body.encode())

    assert sent == {"content-type": None}, "the request must carry no Content-Type"
    assert resp.status_code == 200, resp.text
    assert resp.json()["success"] is True
    # The JSON was parsed, not ignored: the email carries the submitted address.
    feedback = mail.call_args.args[0]
    assert feedback.userEmail == "p0-waitlist@example.com"
    assert feedback.pageUrl == "pricing"
