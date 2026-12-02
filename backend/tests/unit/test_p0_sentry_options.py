"""Production's Sentry options scrub PII from a real request event (P0.3).

Guards B6 (sentry-sdk 1.45 -> 2.x: auto-enabled integrations, scope API
changes, ``SentryAsgiMiddleware`` likely dropped for the starlette/fastapi
integrations). F-SEC-07: cookies, auth headers, API keys in the query string
and user emails must never leave the process.

The options are the ones ``main.py`` passes to ``sentry_sdk.init`` —
``build_sentry_options()``, integrations and both hooks included — with only a
capturing transport added. A request goes through ``SentryAsgiMiddleware``
wrapping a tiny ASGI app that raises, so the event carries real request data
(a ``capture_message`` event has none and could not show scrubbing).

No ``Hub``: it is deprecated in 2.x and gone in 3.x. The previous global client
is restored in teardown. On the pinned 1.45.1 the SDK has no other public way
to read or restore the global client, so the fixture uses the 2.x scope API
when it exists and falls back to the 1.x hub only when it does not; after B6
that fallback is dead code and should be deleted.
"""

import json

import pytest
import sentry_sdk
from sentry_sdk.integrations.asgi import SentryAsgiMiddleware
from sentry_sdk.transport import Transport

from main import build_sentry_options

DSN = "https://public@example.ingest.sentry.io/1"

SECRETS = {
    "cookie": "session=cookie-secret-p0; __client=clerk-cookie-secret-p0",
    "authorization": "Bearer jwt-secret-p0",
    "x-api-key": "tru8_sk_header_secret_p0",
    "query": "apiKey=tru8_sk_query_secret_p0&compact=true",
    "email": "alice.p0@example.com",
}
NEEDLES = [
    "cookie-secret-p0",
    "clerk-cookie-secret-p0",
    "jwt-secret-p0",
    "tru8_sk_header_secret_p0",
    "tru8_sk_query_secret_p0",
    "alice.p0@example.com",
]


class _Capture(Transport):
    def __init__(self, options=None):
        super().__init__(options)
        self.events = []

    def capture_event(self, event):  # 1.x path for error events
        self.events.append(event)

    def capture_envelope(self, envelope):  # 2.x path
        event = envelope.get_event()
        if event is not None:
            self.events.append(event)

    def flush(self, timeout, callback=None):
        pass

    def kill(self):
        pass


def _global_client_accessors():
    if hasattr(sentry_sdk, "get_global_scope"):  # sentry-sdk >= 2
        scope = sentry_sdk.get_global_scope()
        return (lambda: scope.client), scope.set_client
    hub = sentry_sdk.Hub.current  # 1.x only; delete with B6
    return (lambda: hub.client), hub.bind_client


@pytest.fixture
def capture():
    get_client, set_client = _global_client_accessors()
    previous = get_client()
    transport = _Capture()
    opts = build_sentry_options(DSN, "production")
    sentry_sdk.init(**opts, transport=transport)
    try:
        yield transport
    finally:
        current = get_client()
        if current is not None and current is not previous:
            current.close(timeout=0)
        set_client(previous)


class _Boom(RuntimeError):
    pass


async def _app(scope, receive, send):
    sentry_sdk.set_user({"id": "user_p0", "email": SECRETS["email"]})
    sentry_sdk.set_extra("email", SECRETS["email"])
    raise _Boom("request handler failed")


async def _call(app):
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/api/v1/checks",
        "raw_path": b"/api/v1/checks",
        "query_string": SECRETS["query"].encode(),
        "root_path": "",
        "server": ("api.example.test", 443),
        "client": ("203.0.113.9", 5555),
        "headers": [
            (b"host", b"api.example.test"),
            (b"user-agent", b"p0-sentry-test-agent"),
            (b"cookie", SECRETS["cookie"].encode()),
            (b"authorization", SECRETS["authorization"].encode()),
            (b"x-api-key", SECRETS["x-api-key"].encode()),
        ],
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        pass

    await app(scope, receive, send)


def test_options_are_what_production_passes():
    """B6: the hooks and integrations production wires are in the options."""
    import main

    opts = build_sentry_options(DSN, "production")
    assert opts["before_send"] is main._scrub_event_pii
    assert opts["before_breadcrumb"] is main._filter_breadcrumb
    assert opts["send_default_pii"] is False
    assert opts["max_breadcrumbs"] == 100
    assert [type(i).__name__ for i in opts["integrations"]] == ["LoggingIntegration"]


async def test_request_event_is_scrubbed(capture):
    """B6: an unhandled request error reaches Sentry with no cookie, auth
    header, API key, query secret or email in it."""
    with pytest.raises(_Boom):
        await _call(SentryAsgiMiddleware(_app))
    sentry_sdk.flush(timeout=2)

    errors = [e for e in capture.events if e.get("exception")]
    assert len(errors) == 1, capture.events
    event = errors[0]
    dumped = json.dumps(event, default=str)

    # Not vacuous: the event is the request failure and carries request data.
    assert "_Boom" in dumped
    assert "p0-sentry-test-agent" in dumped
    assert event["request"]["url"].endswith("/api/v1/checks")

    for needle in NEEDLES:
        assert needle not in dumped, f"{needle!r} leaked to Sentry"
    assert event["request"]["query_string"] == "[REDACTED]"
    assert "email" not in event.get("user", {})
