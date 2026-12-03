# B1b — Pre-auth upload guard + app-wide body cap: design (2026-12-03, rev 2)

> **Rev 2 = rev 1 after independent review** (verdict: sound with changes; prototype run against `main.app` and a real uvicorn socket). Applied below as *[D#]*:
> *[D1]* **Sentry's FastAPI integration parses bodies ≤ 10,000 bytes BEFORE the handler** (`sentry_sdk/integrations/fastapi.py:112` → `starlette.py:566-584`, `request.body()` then an unlimited `request.form()`, cached), so with prod options a forged bearer still triggered a form parse and a two-file upload passed `max_files=1`. Fix: `max_request_body_size="never"` in `build_sentry_options` (also stops request bodies reaching Sentry at all); T5/T13 also run with the real options initialised. · *[D2]* `form.get("file")` is Starlette's `UploadFile`; `checks.py` imports FastAPI's subclass, so `isinstance` must use Starlette's class or every upload 422s. · *[D3]* every use of the file stays inside `async with request.form()`. · *[D4]* the guard catches **any** exception and decides by its overflow flag (on `/mcp` it arrived as an `ExceptionGroup`; SlowAPI re-raises). · *[D5]* T9 runs inside the MCP session manager. · *[D6]* real httptools: declared-length 413 is clean and the connection is reusable; after a streamed overflow the connection stays open while the client streams (bytes discarded) → the streamed-overflow 413 carries `connection: close`, the declared one does not. · *[D7]* two files → Starlette's `{"detail": …}` (handler is registered for FastAPI's subclass); the route converts it to the envelope. · *[D8]* C4 also has OpenTelemetry's middleware (innermost, transparent) and Sentry's Starlette patch (outermost); T15 checks relative order only. · *[D9]* bearer precheck uses FastAPI's `get_authorization_scheme_param`, as `HTTPBearer` does. · *[D10]* the upload 413 message says 6 MB (the product limit).

Parent: [security fix plan rev 3](2026-12-02_security_fix_plan.md) §2 B1b, hole #3. Process: design → independent review → build on `sec/b1b-upload-guard` → full pytest + CI (incl. images) → independent verifier → fast-forward `main` → prod checks.

V = verified in code or by running it. I = inferred.

## 0. What the code says (read 2026-12-03)

| # | Fact | Where |
|---|---|---|
| C1 | `/checks/upload` declares `file: UploadFile = File(...)` and `Depends(get_current_user)`. FastAPI reads the form (`await request.form()`) BEFORE it solves dependencies, so multipart is parsed before auth (V). | `checks.py:322-328`; `fastapi/routing.py:247` |
| C2 | `get_current_user` → `verify_token` → `HTTPBearer()`; a missing header or non-Bearer scheme is **403** "Not authenticated"; a bad token is 401 (V). | `auth.py:20, 128-131, 279` |
| C3 | Any exception raised while FastAPI reads a body, other than `HTTPException`, is turned into **400** "There was an error parsing the body" (V). So a cap that raises from `receive` is rewritten unless the guard also owns the response. | `fastapi/routing.py:281-287` |
| C4 | Middleware is added in this order: SlowAPI `:284`, CORS `:300`, MCPCors `:342`, GZip `:346`, Sentry `:510`, CorrelationId `:521`, X402 (off in prod) `:703`. Last added = outermost (V). | `main.py` |
| C5 | App-level CORS answers preflights itself and never calls downstream; it adds CORS headers to responses from anything inside it (V). MCPCors strips `Origin` before app-level CORS on `/mcp` (V). | `mcp_cors.py:108-171` |
| C6 | CorrelationId sets a contextvar before `call_next` (V) → an inner guard can read `get_correlation_id()` for the error envelope. | `correlation.py:40-52` |
| C7 | Error envelope: `{"error": {"code", "message", "status", "request_id"?}}`; a 413 today carries code `HTTP_413` (not in the map) (V). | `exceptions.py:52-74, 110-125` |
| C8 | Callers: web sends `Authorization: Bearer <token>` only if it has a token, one form field `file`, branches on **413 and 429 only** (V). Mobile always sends the bearer, one field `file`, no status branching (V). | `web/lib/api.ts:640-668`; `mobile/lib/api.ts:222-245` |
| C9 | Starlette 0.41.3 `request.form(max_files=, max_fields=)`; non-file parts capped at 1 MB; a `MultiPartException` becomes `HTTPException(400)` (V). File parts spool to a temp file past 1 MB (V). | `starlette/formparsers.py:126-202`, `requests.py:252-280` |
| C10 | Prod server: `uvicorn[standard]==0.27.0` → **httptools** 0.8.0, one worker (V). The in-process test transport (`ASGITransport`) does not exercise how httptools handles a response sent before the body is read. | `requirements.txt:3`, `constraints.txt:72`, `entrypoint.sh:64` |
| C11 | No app-wide body cap exists; every JSON route reads its whole body before auth (C1's mechanism applies to JSON too) (V). Cloudflare's own cap is 100 MB (I). | `main.py` |

## 1. Correction to the plan

The plan says a header-presence check "closes the unauthenticated half of hole #3". **It does not.** `Authorization: Bearer x` passes a presence check and FastAPI still parses the multipart body before rejecting the token (C1). A presence check only stops callers that send no header at all.

**The fix is to authenticate before parsing.** The route stops declaring `File(...)` and parses the form itself after `get_current_user` has resolved, and Sentry stops reading request bodies *[D1]*. Then nothing reads the body until auth has passed. The ASGI guard stays as a cheap outer filter and as the stream-counted size cap, which is the only thing that bounds what a signed-in caller can send.

## 2. Design

### 2.1 `app/middleware/request_guard.py`, `RequestGuardMiddleware` (pure ASGI)
For `scope["type"] == "http"` only; lifespan and websocket pass through untouched.

1. **Bearer precheck** on `POST` to `/api/v1/checks/upload` (exact path; `redirect_slashes=False` means no `/upload/` variant). The check mirrors `HTTPBearer`: the header is present, the scheme is `bearer` (case-insensitive) and the credential is non-empty. Otherwise the guard answers **401** with the envelope (code `UNAUTHORIZED`, message "Not authenticated") and `WWW-Authenticate: Bearer`, without calling the app. Other methods pass through (OPTIONS reaches CORS first anyway; GET stays 405).
2. **Body limit**, per path: `/api/v1/checks/upload` → `MAX_UPLOAD_BODY_BYTES` (7 MiB); everything else → `MAX_REQUEST_BODY_BYTES` (2 MiB). Both are settings, so Railway env can raise them without a code change. They are not flags, so `FLAGS.md` is unaffected (`flag_register._is_flag` matches only `ENABLE_*` and `*_ENABLED`).
   - A `Content-Length` over the limit → **413** before the app is called.
   - An unparsable `Content-Length` → treated as unknown and counted.
   - `receive` is wrapped to count `http.request` body bytes. On overflow it sets a flag and raises `RequestBodyTooLarge` (a plain `Exception`).
   - `send` is wrapped. Once the flag is set, the app's own response is discarded, whatever it is (FastAPI's 400 from C3, the MCP SDK's JSON-RPC error, or nothing because the exception propagated). The guard then sends its own 413 if no response has started.
   - If the app had already started a response before the overflow (a streaming endpoint that reads lazily; none exists today, I), the status cannot change. The guard stops forwarding and re-raises, so the server closes the connection.
   - 413 envelope: code `HTTP_413` (matches today's route 413, C7), message "Request body too large. Maximum is N MB.", `request_id` from C6.
3. **One log line per refusal**, at warning level: method, path, the reason (`no_bearer` / `declared_length` / `streamed_length`) and the byte figures. No headers and no body. This makes a false positive (a legitimate caller over the cap) visible.

### 2.2 Registration (`main.py`)
Add it **after SlowAPI (`:284`) and before app-level CORS (`:300`)**, so it sits inside CORS and outside SlowAPI and the router:
- A preflight never reaches it (C5), so the web's cross-origin upload keeps working.
- Its 401 and 413 pass out through CORS (allowed origins get `Access-Control-Allow-Origin` + credentials) and through CorrelationId (`X-Correlation-ID`). The web can therefore read the 413 and show its "too large" message (C8).
- `/mcp` is covered too: MCPCors → app-level CORS → guard → mount.

A comment states the ordering rule, as the MCPCors block does, and a structural test pins it.

### 2.3 Route change (`checks.py` upload)
- The signature becomes `(request: Request, current_user = Depends(get_current_user))`. Because there is no body parameter, FastAPI reads nothing before auth.
- Body: `async with request.form(max_files=1, max_fields=2) as form:`, then `file = form.get("file")`.
  - Missing or not an `UploadFile` → raise `RequestValidationError` with `loc ("body","file")`, type `missing`. This gives the same 422 envelope as today (pinned by a test written **before** the change).
  - A second file or too many fields → 400 (C9). Neither client sends more than one field (C8).
- Everything after that (type, 6 MB, extension, storage, `register_upload`, response shape) is unchanged.
- The `@limiter.limit("10/minute")` order is unchanged relative to auth. It now also runs before the parse.
- OpenAPI: restore the multipart schema with `openapi_extra` (a `file` binary, required). A test pins that it is present.

### 2.4 Status change, stated
An upload with no or a non-Bearer `Authorization` header now gets **401 instead of 403**. B4 makes the same change app-wide. No client branches on 403 (C8). The P0.3 test already accepts both.

## 3. Sizing the default cap (2 MiB)
- `/checks*`, `/agent/*`, MCP tool calls: claim ≤ 10,000 chars, URL ≤ 2,048 (V `checks.py:300-306`) → a few KB of JSON.
- Stripe events: list fields are truncated to 10 items, so typically tens of KB (I). Clerk/Svix user events are a few KB (I).
- Largest internal: `frozen_evidence` from `harness/run_golden_dataset.py`, admin/dev only. The largest whole-run `_freeze.json` on disk is 530 KB (V), and a single request carries one check's share.
- 2 MiB is at least 4× the largest known body. Raising it is an env change. A Stripe event refused by the cap would retry and fail; the refusal log line names the path, so it would be visible on the first attempt.

## 4. Tests
Unit tests, through `main.app` unless stated. Tests marked **(first)** pin today's behaviour before any change.

| # | Case | Expect |
|---|---|---|
| T1 (first) | signed-in upload with no `file` field | 422 envelope, field `body.file` (pins the shape the route change must keep) |
| T2 | P0.3's three tests, unchanged | pass |
| T3 | no `Authorization` | 401 envelope + `WWW-Authenticate: Bearer`; a raw ASGI call proves `receive` was **never called**; nothing stored |
| T4 | `Authorization: Basic x`, and `Bearer ` with an empty credential | 401 |
| T5 | **forged bearer, real `verify_token` (no override)**: record event order with a spy on `Request.form` and on auth | 401; `multipart-parse` **absent**. Signed-in: order `['auth','multipart-parse']`. This is the test that proves hole #3's unauthenticated half is closed. |
| T6 | upload with `Content-Length` > 7 MiB | 413 before the app runs (app spy not called) |
| T7 | upload streamed chunked (generator body, no length), 8 MiB | 413; nothing stored |
| T8 | `POST /api/v1/checks` JSON > 2 MiB, with length and chunked | 413, never FastAPI's 400 (C3) |
| T9 | `POST /mcp/` > 2 MiB | 413 |
| T10 | JSON just under 2 MiB to a JSON route | not 413 (reaches the route) |
| T11 | preflight `OPTIONS /api/v1/checks/upload` from an allowed origin, no auth | 200 + `Access-Control-Allow-Origin` |
| T12 | 401 and 413 with an allowed `Origin` | carry `Access-Control-Allow-Origin`, `-Credentials` and `X-Correlation-ID` |
| T13 | two files in one upload | 400 |
| T14 | OpenAPI for `/upload` | multipart `file` binary, required |
| T15 | structural | guard index in `app.user_middleware` is inside app-level CORS and outside SlowAPI |
| T16 | lifespan / non-http scope | passes through |
| T17 | Stripe and Svix webhook tests | unchanged, pass |
| T18 (integration) | the P0.3 signed-in upload against **real Redis** (issues log #25) | 200, ownership readable |

**CI, real server (`images.yml`, on the booted `api2`, uvicorn + httptools, C10):** curl checks for unauthenticated upload → 401; an 8 MiB upload with length → 413; an 8 MiB chunked upload → 413; a 3 MiB JSON body to `/api/v1/checks` → 413; a preflight from a production `CORS_ORIGINS` origin → 200. This is the only place the real server's early-response handling runs before prod.

Gates before push: full pytest in `backend/.venv` with Docker up; CI green including `images.yml`. No replay bench: B1b touches no pipeline bytes. Then an independent verifier is given the diff and this doc, not the builder's notes.

## 5. Prod verification (free, no paid run)
Health. `POST /api/v1/checks/upload` with no auth → 401 + CORS header for `https://www.trueight.com`; with `Authorization: Bearer x` → 401 (and fast). An 8 MiB body → 413. `/mcp/` initialize → tools/list. The founder makes one signed-in dashboard image upload (needs a real session).

## 6. Not fixed here
- Signed-in callers still reach python-multipart. The parser is now bounded at 7 MiB and already on 0.0.34 (B1a).
- Starlette form-limit advisories: B4.
- `/mcp` gets 2 MiB now; mcp 1.30's own 4 MB cap arrives at B4.
- Rate limiting still runs inside the route (slowapi decorator).
- Build verifier finding 3 (accepted): when a signed-in, chunked upload passes 7 MiB mid-parse, Starlette's `MultiPartParser` leaves its temp file (≤ 7 MiB) to garbage collection, because it closes files only on `MultiPartException`. Bounded and signed-in only. Revisit at B4 (Starlette 1.x).

## 8. Build record (2026-12-03)
- `01f3f5f`: guard, auth-first route, Sentry `never`, tests (41), CI real-server step. Mutation runs: removing the Sentry option, registering the guard outside CORS, and reverting the route to `File(...)` each turn their tests red.
- Independent build verifier: **pass with fixes**. Linux Images run 47085103576 passed the real-server step (401, 401, 413, 413 + `connection: close`, 413, 200, 4 refusal log lines). Fixes applied in the follow-up commit:
  1. A client aborting mid-upload raised an unhandled `ClientDisconnect` (an ERROR log, a likely Sentry event). The route now returns the quiet 400 FastAPI used to give, and a test covers it (mutation-checked).
  2. The CI step's `cat` lines could fail on a missing body file (curl exits 56 after the server's early close), so they now tolerate it, and the chunked check retries once on `000`.
  3. Accepted; see §6.
- `0ae6535`: the fixes above. CI run green (4,974 passed) and the Images real-server step green on Linux.
- **Deployed 2026-12-03:** `main` fast-forwarded to `0ae6535` (founder-approved); Railway live in ~80 s. Prod checks §5: 11/11 pass (health on `0ae6535`; 401 + CORS + `www-authenticate`; forged bearer 401 in 0.2 s; 8 MiB → 413 + CORS with the upload message; 3 MiB JSON → 413; preflight 200; `/mcp/` tools/list 3 tools; health after). Owed: one signed-in dashboard image upload.

## 7. Rollback
One commit, no migration. `git revert` or Railway "redeploy previous". The limits can be raised by env without a deploy of new code.
