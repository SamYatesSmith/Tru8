"""B1b: the request guard, and the upload route authenticating before it parses.

Design + review: audit/2026-12-03_b1b_upload_guard_design.md (T-numbers below
refer to its test table). Two layers:

* The guard on its own, around a stand-in app: the mechanics (what is refused,
  that the app and `receive` are never called, how a streamed overflow ends).
* The real `main.app`: the wiring (registration inside CORS, the upload route
  parsing only after auth, /mcp and JSON routes covered, CORS headers on the
  guard's own responses). Ordering faults only show up against the real app.

Plus one test with the production Sentry options initialised, because Sentry's
FastAPI integration used to parse small bodies before the route ran (D1), and
no test that leaves Sentry off can see that.
"""

import contextlib
import io
import json

import pytest
import sentry_sdk
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from PIL import Image
from sentry_sdk.transport import Transport
from slowapi.middleware import SlowAPIMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Mount

import main
from app.api.v1 import checks
from app.core.auth import get_current_user
from app.core.exceptions import register_exception_handlers
from app.core.rate_limit import limiter
from app.middleware.request_guard import RequestGuardMiddleware
from app.services import upload_ownership
from app.services.storage import LocalStorageBackend, storage_service

UPLOAD = "/api/v1/checks/upload"
MiB = 1024 * 1024
USER = {"id": "user_b1b_guard", "email": "b1b-guard@example.com"}
ALLOWED_ORIGIN = (main.dev_origins if main.is_dev else main.settings.CORS_ORIGINS)[0]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _Probe:
    """A stand-in app that records whether it ran and what it read."""

    def __init__(self, read_body=True, respond=True, swallow=False, start_first=False):
        self.called = False
        self.read_body = read_body
        self.respond = respond
        self.swallow = swallow
        self.start_first = start_first

    async def __call__(self, scope, receive, send):
        self.called = True
        if scope["type"] != "http":
            return
        if self.start_first:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        if self.read_body:
            try:
                while True:
                    message = await receive()
                    if not message.get("more_body"):
                        break
            except Exception:
                if not self.swallow:
                    raise
                # What FastAPI does with an error while reading a body.
                await PlainTextResponse("parse error", status_code=400)(
                    scope, receive, send
                )
                return
        if self.start_first:
            await send({"type": "http.response.body", "body": b"done"})
            return
        if self.respond:
            await PlainTextResponse("ok")(scope, receive, send)


def _guard(app, **kw):
    kw.setdefault("default_limit", 1000)
    kw.setdefault(
        "path_limits", {"/up": (5000, "File too large. Maximum size is 6MB.")}
    )
    kw.setdefault("bearer_paths", ["/up"])
    return RequestGuardMiddleware(app, **kw)


async def _call(asgi, path="/x", method="POST", headers=(), chunks=(b"",)):
    """Drive an ASGI app by hand; return (status, headers, body, receive_calls)."""
    chunks = list(chunks)
    calls = {"n": 0}
    sent = []

    async def receive():
        calls["n"] += 1
        if chunks:
            body = chunks.pop(0)
            return {"type": "http.request", "body": body, "more_body": bool(chunks)}
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }
    await asgi(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return start["status"], dict(start["headers"]), body, calls["n"]


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


def _multipart(parts, boundary="b1bboundary"):
    """(field, filename, content_type, data) parts -> (body, content-type)."""
    out = b""
    for field, filename, ctype, data in parts:
        out += (
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
                f'filename="{filename}"\r\nContent-Type: {ctype}\r\n\r\n'
            ).encode()
            + data
            + b"\r\n"
        )
    out += f"--{boundary}--\r\n".encode()
    return out, f"multipart/form-data; boundary={boundary}"


async def _stream(data: bytes, size=256 * 1024):
    for i in range(0, len(data), size):
        yield data[i : i + size]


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


@pytest.fixture
def upload_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(storage_service, "_backend", LocalStorageBackend())
    store = {}
    monkeypatch.setattr(upload_ownership, "_redis", lambda: _FakeRedis(store))
    limiter.reset()
    yield store
    limiter.reset()
    main.app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def form_parses(monkeypatch):
    """Records every multipart/urlencoded form parse, by anyone."""
    events = []
    real = Request._get_form

    async def spy(self, *a, **kw):
        events.append("multipart-parse")
        return await real(self, *a, **kw)

    monkeypatch.setattr(Request, "_get_form", spy)
    return events


def _signed_in(events=None):
    async def _user():
        if events is not None:
            events.append("auth")
        return USER

    main.app.dependency_overrides[get_current_user] = _user


def _client(app=None):
    return AsyncClient(
        transport=ASGITransport(app=app or main.app), base_url="http://test"
    )


def _nothing_stored(store, tmp_path):
    uploads = tmp_path / "uploads"
    return store == {} and (not uploads.exists() or not any(uploads.iterdir()))


# ---------------------------------------------------------------------------
# The guard on its own
# ---------------------------------------------------------------------------


async def test_no_bearer_is_401_without_calling_the_app_or_reading_the_body():
    app = _Probe()
    status, headers, body, reads = await _call(
        _guard(app), path="/up", chunks=[b"x" * 10]
    )
    assert status == 401
    assert headers[b"www-authenticate"] == b"Bearer"
    assert json.loads(body)["error"] == {
        "code": "UNAUTHORIZED",
        "message": "Not authenticated",
        "status": 401,
    }
    assert not app.called and reads == 0


@pytest.mark.parametrize(
    "value",
    ["Basic dXNlcjpwYXNz", "Bearer", "Bearer ", "Token abc", "bearerabc", ""],
)
async def test_bearer_precheck_matches_httpbearer(value):
    """Anything HTTPBearer would refuse for its shape (D9)."""
    app = _Probe()
    status, *_ = await _call(
        _guard(app), path="/up", headers=[("Authorization", value)]
    )
    assert status == 401 and not app.called


@pytest.mark.parametrize("value", ["Bearer abc", "bearer abc", "BEARER a.b.c"])
async def test_a_bearer_of_any_case_passes_the_precheck(value):
    app = _Probe()
    status, *_ = await _call(
        _guard(app), path="/up", headers=[("Authorization", value)]
    )
    assert status == 200 and app.called


async def test_precheck_is_post_only_and_path_exact():
    app = _Probe()
    assert (await _call(_guard(app), path="/up", method="GET"))[0] == 200
    assert (await _call(_guard(_Probe()), path="/up/", method="POST"))[0] == 200
    assert (await _call(_guard(_Probe()), path="/other", method="POST"))[0] == 200


async def test_declared_length_over_the_cap_is_413_before_the_app():
    app = _Probe()
    status, headers, body, reads = await _call(
        _guard(app), headers=[("Content-Length", "1001")], chunks=[b"x" * 1001]
    )
    assert status == 413 and not app.called and reads == 0
    assert b"connection" not in headers  # the connection stays usable (D6)
    error = json.loads(body)["error"]
    assert error["code"] == "HTTP_413"
    assert error["message"].startswith("Request body too large.")


async def test_per_path_cap_and_message():
    app = _Probe()
    ok = await _call(
        _guard(app),
        path="/up",
        headers=[("Authorization", "Bearer t"), ("Content-Length", "4000")],
        chunks=[b"x" * 4000],
    )
    assert ok[0] == 200
    status, _, body, _ = await _call(
        _guard(_Probe()),
        path="/up",
        headers=[("Authorization", "Bearer t"), ("Content-Length", "5001")],
    )
    assert status == 413
    assert (
        json.loads(body)["error"]["message"] == "File too large. Maximum size is 6MB."
    )


async def test_default_message_names_the_cap_in_mb():
    status, _, body, _ = await _call(
        _guard(_Probe(), default_limit=2 * MiB),
        headers=[("Content-Length", str(3 * MiB))],
    )
    assert status == 413
    assert (
        json.loads(body)["error"]["message"]
        == "Request body too large. Maximum is 2 MB."
    )


@pytest.mark.parametrize("swallow", [False, True])
async def test_streamed_overflow_is_413_whatever_the_app_did(swallow):
    """No Content-Length: counted as it streams. Whether the app lets the error
    out or answers it itself (FastAPI's 400), the client gets the guard's 413."""
    app = _Probe(swallow=swallow)
    status, headers, body, _ = await _call(_guard(app), chunks=[b"x" * 600, b"x" * 600])
    assert status == 413
    assert headers[b"connection"] == b"close"  # D6
    assert json.loads(body)["error"]["code"] == "HTTP_413"
    assert b"parse error" not in body


async def test_unparsable_content_length_falls_back_to_counting():
    status, *_ = await _call(
        _guard(_Probe()), headers=[("Content-Length", "lots")], chunks=[b"x" * 1500]
    )
    assert status == 413


async def test_overflow_wrapped_in_an_exception_group_is_still_413():
    """D4: on /mcp the error arrives inside an ExceptionGroup."""

    async def app(scope, receive, send):
        try:
            await receive()
            await receive()
        except Exception as exc:
            raise ExceptionGroup("task group", [exc])

    status, *_ = await _call(_guard(app), chunks=[b"x" * 600, b"x" * 600])
    assert status == 413


async def test_an_unrelated_error_is_not_turned_into_413():
    async def app(scope, receive, send):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await _call(_guard(app), chunks=[b"x"])


async def test_overflow_after_the_app_began_responding_aborts():
    """A response already under way cannot become a 413: the guard drops the
    tail and raises, so the server aborts the connection."""
    app = _Probe(start_first=True, swallow=True)
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"x" * 2000, "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/x", "headers": []}
    with pytest.raises(Exception):
        await _guard(app)(scope, receive, send)
    assert [m["type"] for m in sent] == ["http.response.start"]


async def test_a_body_under_the_cap_passes_untouched():
    status, _, body, _ = await _call(_guard(_Probe()), chunks=[b"x" * 500, b"x" * 500])
    assert status == 200 and body == b"ok"


async def test_non_http_scopes_pass_through():
    app = _Probe()

    async def receive():
        return {"type": "lifespan.startup"}

    async def send(message):
        pass

    await _guard(app)({"type": "lifespan"}, receive, send)
    assert app.called


# ---------------------------------------------------------------------------
# The real app: wiring
# ---------------------------------------------------------------------------


def test_guard_sits_inside_app_level_cors_and_outside_slowapi():
    """T15. `user_middleware` is outermost-first. Only relative order is
    asserted: Sentry adds layers not listed here (D8; OpenTelemetry left in B3)."""
    order = [m.cls for m in main.app.user_middleware]
    assert order.index(CORSMiddleware) < order.index(RequestGuardMiddleware), (
        "The guard must be added BEFORE the app-level CORSMiddleware so CORS wraps "
        "it; outside CORS, its 401/413 lack CORS headers and web uploads break."
    )
    assert order.index(RequestGuardMiddleware) < order.index(SlowAPIMiddleware)


async def test_unauthenticated_upload_is_401_and_never_parsed(
    upload_env, tmp_path, form_parses
):
    """T3, through main.app."""
    data, ctype = _multipart([("file", "a.png", "image/png", _png())])
    async with _client() as c:
        resp = await c.post(UPLOAD, content=data, headers={"Content-Type": ctype})
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == "Bearer"
    assert resp.json()["error"]["code"] == "UNAUTHORIZED"
    assert form_parses == []
    assert _nothing_stored(upload_env, tmp_path)


async def test_forged_bearer_is_refused_before_any_parse(
    upload_env, tmp_path, form_parses
):
    """T5. The real verify_token (no override): a made-up token passes the
    precheck and must still be refused before the multipart body is read."""
    data, ctype = _multipart([("file", "a.png", "image/png", _png())])
    async with _client() as c:
        resp = await c.post(
            UPLOAD,
            content=data,
            headers={"Content-Type": ctype, "Authorization": "Bearer x"},
        )
    assert resp.status_code == 401
    assert form_parses == []
    assert _nothing_stored(upload_env, tmp_path)


async def test_signed_in_upload_authenticates_then_parses(upload_env, form_parses):
    _signed_in(form_parses)
    data, ctype = _multipart([("file", "a.png", "image/png", _png())])
    async with _client() as c:
        resp = await c.post(
            UPLOAD,
            content=data,
            headers={"Content-Type": ctype, "Authorization": "Bearer x"},
        )
    assert resp.status_code == 200, resp.text
    assert form_parses == ["auth", "multipart-parse"]


async def test_upload_with_declared_length_over_cap_is_413(
    upload_env, tmp_path, form_parses
):
    """T6."""
    _signed_in()
    big = b"\x89PNG\r\n\x1a\n" + b"\0" * (8 * MiB)
    data, ctype = _multipart([("file", "big.png", "image/png", big)])
    async with _client() as c:
        resp = await c.post(
            UPLOAD,
            content=data,
            headers={"Content-Type": ctype, "Authorization": "Bearer x"},
        )
    assert resp.status_code == 413
    assert resp.json()["error"]["message"] == "File too large. Maximum size is 6MB."
    assert form_parses == []
    assert _nothing_stored(upload_env, tmp_path)


async def test_chunked_upload_over_cap_is_413(upload_env, tmp_path):
    """T7: no Content-Length; the stream count stops it."""
    _signed_in()
    big = b"\x89PNG\r\n\x1a\n" + b"\0" * (8 * MiB)
    data, ctype = _multipart([("file", "big.png", "image/png", big)])
    async with _client() as c:
        resp = await c.post(
            UPLOAD,
            content=_stream(data),
            headers={"Content-Type": ctype, "Authorization": "Bearer x"},
        )
    assert resp.status_code == 413
    assert resp.headers["connection"] == "close"
    assert _nothing_stored(upload_env, tmp_path)


async def test_two_files_is_400_in_the_envelope(upload_env, tmp_path):
    """T13 (D7): Starlette's own 400 is converted to the app's envelope."""
    _signed_in()
    data, ctype = _multipart(
        [
            ("file", "a.png", "image/png", _png()),
            ("file2", "b.png", "image/png", _png()),
        ]
    )
    async with _client() as c:
        resp = await c.post(
            UPLOAD,
            content=data,
            headers={"Content-Type": ctype, "Authorization": "Bearer x"},
        )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "BAD_REQUEST"
    assert _nothing_stored(upload_env, tmp_path)


async def test_client_abort_mid_upload_is_a_quiet_400_not_a_500(upload_env, tmp_path):
    """Verifier finding 1: before B1b FastAPI wrapped a body-read failure in a
    400; with the route parsing the form itself, a disconnect must still not
    surface as an unhandled exception."""
    _signed_in()
    data, ctype = _multipart([("file", "a.png", "image/png", _png() + b"\0" * 50_000)])
    messages = [
        {"type": "http.request", "body": data[: len(data) // 2], "more_body": True},
        {"type": "http.disconnect"},
    ]
    sent = []

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": UPLOAD,
        "raw_path": UPLOAD.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"content-type", ctype.encode()),
            (b"authorization", b"Bearer x"),
        ],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }
    await main.app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 400
    assert _nothing_stored(upload_env, tmp_path)


@pytest.mark.parametrize("chunked", [False, True])
async def test_json_route_over_default_cap_is_413_not_400(chunked):
    """T8: FastAPI turns a body-read error into 400; the guard's 413 wins."""
    payload = json.dumps({"input_type": "text", "content": "x" * (3 * MiB)}).encode()
    async with _client() as c:
        resp = await c.post(
            "/api/v1/checks/stream",
            content=_stream(payload) if chunked else payload,
            headers={"Content-Type": "application/json"},
        )
    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == "HTTP_413"


async def test_json_just_under_the_cap_reaches_the_route():
    """T10."""
    payload = json.dumps({"pad": "x" * (2 * MiB - 100)}).encode()
    assert len(payload) < 2 * MiB
    async with _client() as c:
        resp = await c.post(
            "/api/v1/checks/stream",
            content=payload,
            headers={"Content-Type": "application/json"},
        )
    # Read in full, then refused by auth: the cap did not fire.
    assert resp.status_code in (401, 403), resp.text


async def test_mcp_declared_length_over_cap_is_413_through_main_app():
    """T9a: the mount is covered (refused before the MCP app runs)."""
    async with _client() as c:
        resp = await c.post(
            "/mcp/",
            content=b"{" + b" " * (3 * MiB) + b"}",
            headers={"Content-Type": "application/json"},
        )
    assert resp.status_code == 413


async def test_mcp_streamed_overflow_is_413_with_the_real_transport():
    """T9b (D4, D5): the real MCP transport, with its session manager running,
    reads the body and fails inside a task group; the client still gets 413."""
    server = main._tru8_mcp_server
    manager = StreamableHTTPSessionManager(
        app=server._mcp_server,
        json_response=server.settings.json_response,
        stateless=True,
        security_settings=server.settings.transport_security,
    )
    app = RequestGuardMiddleware(
        Mount("/mcp", app=StreamableHTTPASGIApp(manager)), default_limit=2 * MiB
    )
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/list",
            "params": {"pad": "x" * (3 * MiB)},
        }
    ).encode()
    async with manager.run():
        async with _client(app) as c:
            resp = await c.post(
                "/mcp/",
                content=_stream(body),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
            )
    assert resp.status_code == 413


async def test_preflight_upload_from_the_web_origin_needs_no_auth():
    """T11: the browser's preflight carries no Authorization."""
    async with _client() as c:
        resp = await c.options(
            UPLOAD,
            headers={
                "Origin": ALLOWED_ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization",
            },
        )
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == ALLOWED_ORIGIN


@pytest.mark.parametrize(
    "headers,expected",
    [
        ({}, 401),
        ({"Authorization": "Bearer x", "Content-Length": str(8 * MiB)}, 413),
    ],
)
async def test_guard_responses_carry_cors_and_correlation_headers(
    upload_env, headers, expected
):
    """T12: the web app can only read a 401/413 that carries CORS headers."""
    async with _client() as c:
        req = c.build_request(
            "POST",
            UPLOAD,
            content=b"x",
            headers={
                "Origin": ALLOWED_ORIGIN,
                "Content-Type": "multipart/form-data; boundary=z",
            },
        )
        for k, v in headers.items():
            req.headers[k] = v
        resp = await c.send(req)
    assert resp.status_code == expected
    assert resp.headers["access-control-allow-origin"] == ALLOWED_ORIGIN
    assert resp.headers["access-control-allow-credentials"] == "true"
    assert resp.json()["error"]["request_id"] == resp.headers["x-correlation-id"]


def test_openapi_still_documents_the_upload_file():
    """T14."""
    body = main.app.openapi()["paths"][UPLOAD]["post"]["requestBody"]
    schema = body["content"]["multipart/form-data"]["schema"]
    assert body["required"] is True
    assert schema["required"] == ["file"]
    assert schema["properties"]["file"] == {"type": "string", "format": "binary"}


# ---------------------------------------------------------------------------
# With the production Sentry options (D1)
# ---------------------------------------------------------------------------


class _NoSend(Transport):
    def __init__(self, options=None):
        super().__init__(options)

    def capture_event(self, event):
        pass

    def capture_envelope(self, envelope):
        pass

    def flush(self, timeout, callback=None):
        pass

    def kill(self):
        pass


@contextlib.contextmanager
def _sentry(**overrides):
    hub = sentry_sdk.Hub.current  # 1.x; B6 moves this to the global scope
    previous = hub.client
    opts = main.build_sentry_options(
        "https://public@o0.ingest.sentry.io/0", "production"
    )
    opts.update(overrides)
    sentry_sdk.init(**opts, transport=_NoSend)
    try:
        yield
    finally:
        current = hub.client
        if current is not None and current is not previous:
            current.close(timeout=0)
        hub.bind_client(previous)


def _fresh_checks_app():
    """Routes built AFTER Sentry init, as in production (main.py initialises
    Sentry before it includes the routers): Sentry's FastAPI patch applies at
    route creation, so main.app's import-time routes cannot show it."""
    app = FastAPI()
    register_exception_handlers(app)
    app.state.limiter = limiter
    app.include_router(checks.router, prefix="/api/v1/checks")
    return app


@pytest.mark.parametrize(
    "body_size_option,parsed_before_auth",
    [
        (None, False),  # production options
        ("medium", True),  # control: the pre-B1b default, proving the test can see it
    ],
)
async def test_sentry_never_parses_an_upload_before_auth(
    upload_env, form_parses, body_size_option, parsed_before_auth
):
    overrides = (
        {} if body_size_option is None else {"max_request_body_size": body_size_option}
    )
    data, ctype = _multipart([("file", "a.png", "image/png", _png())])
    assert len(data) < 10_000  # inside the "medium" window
    with _sentry(**overrides):
        app = _fresh_checks_app()
        async with _client(app) as c:
            resp = await c.post(
                UPLOAD,
                content=data,
                headers={"Content-Type": ctype, "Authorization": "Bearer x"},
            )
    assert resp.status_code == 401
    assert (form_parses != []) is parsed_before_auth


async def test_two_files_refused_with_sentry_on(upload_env, form_parses):
    """D1: Sentry's cached, unlimited form used to satisfy max_files=1."""
    data, ctype = _multipart(
        [
            ("file", "a.png", "image/png", _png()),
            ("file2", "b.png", "image/png", _png()),
        ]
    )
    with _sentry():
        app = _fresh_checks_app()

        async def _user():
            return USER

        app.dependency_overrides[get_current_user] = _user
        async with _client(app) as c:
            resp = await c.post(
                UPLOAD,
                content=data,
                headers={"Content-Type": ctype, "Authorization": "Bearer x"},
            )
    assert resp.status_code == 400
    assert upload_env == {}
