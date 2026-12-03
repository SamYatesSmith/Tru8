# Security and dependency remediation plan (2026-12-02, rev 3)

> **Rev 3 = rev 2 after independent design review** (verdict: sound with changes; 20 spot-checks, 11 findings, applied below and marked *[R#]*). Two rev-2 instructions would have shipped defects (*[R1]* SSE session scope backwards, *[R2]* BMP dropped). *[R3]* ("CI tests a different Next") was **wrong** — overturned by the P0 design review and the CI log (Next 14.2.35); see P0.

Rev 1 was a list of version bumps. This revision is built from code-level impact analysis: every advisory triaged for reachability in OUR code (file:line), every target version checked for breaking changes against the APIs we call, and every proposed set resolved with `pip install --dry-run` on Linux Python 3.12 / an npm lockfile rebuild. Evidence sits in the session scratchpad (`backend_near/`, `backend_major/`, `proposed_package-lock.json`, `pipaudit.json`, `npmaudit_root.json`); scratchpad is not durable, so the findings that matter are restated here.

V = verified (run, or read in source). I = inferred.

## 0. What we are defending, ranked by real exposure

| # | Hole | Reachable by | Evidence | Fixed in |
|---|---|---|---|---|
| 1 | Next image optimiser RCE (SVG via sharp/librsvg GHSA-2464; AVIF via libheif GHSA-2xp9) | **anyone, unauthenticated** | `/_next/image` live; remotePatterns `next.config.js:15-30` incl. `img.clerk.com` (user avatars); bytes not starting `<?xml` go to `sharp().metadata()` before the SVG check (V). Alpine/musl lowers but does not remove (advisory names glibc) | W1 |
| 2 | brotli decoder OOB write (GHSA-9v8h, critical) | **any site we fetch evidence from** | httpx decodes `br` whether or not we asked (`httpx/_decoders.py:324`); brotli arrives via fonttools ← weasyprint (V) | B1 |
| 3 | python-multipart DoS (pp6c, mj87, 5rvq, 6jv3) + Starlette form-limit bypass (GHSA-82w8, 2c2j) | **anyone, unauthenticated** | `/checks/upload` (`checks.py:322-327`): FastAPI parses the form BEFORE `get_current_user` runs — logged order `['multipart-parse','auth']` (V). No app-wide body cap exists (V) | B1 (guard + multipart), B4 (Starlette) |
| 4 | PyPDF2 infinite loop (GHSA-4vvm) | any PDF found during retrieval | sole call site `pdf_evidence.py:126-128` (V) | B2 |
| 5 | certifi trusts compromised emSign roots | network-path attacker, incl. on calls carrying our API keys | every TLS connection uses the certifi bundle (`url_safety.py:404`) (V) | B1 |
| 6 | PyJWT JWKS refetch amplification on unknown `kid` (fhv5, 2gx3); RecursionError→500 (42vr, I) | anyone presenting a forged bearer token | `auth.py:98` (V). HMAC-confusion family NOT reachable: algorithms fixed RS256 `auth.py:105`, ES256 Skyfire `skyfire_provider.py:109` (V) | B4 *[R8]* |
| 7 | OpenTelemetry API traceparent/tracestate parsing CVEs; protobuf GHSA-7gcm | anyone (headers on every request) | `setup_tracing` (`tracing.py:72-117`) instruments FastAPI + HTTPX in prod with **no exporter** — all cost, no benefit (V) | B3 (removal) |
| 8 | Next RSC DoS (h25m, q4gf, 8h8q) | anyone | App Router in use; only an upgrade fixes it | W2 |
| 9 | Pillow open-time bugs (XBM ReDoS xgh8, GIF comment 74r2) | signed-in users | only `Image.open` at `ingest.py:424` (header read, 6 MB cap); decode-time JPEG/FPX/EPS bugs not reachable (no decode, no olefile, no Ghostscript) (V/I) | B2 |
| 10 | mcp advisories (7 high) | mostly not reachable: stateless transport, no WebSocket mount, no MCP client/OAuth (V). DNS-rebinding protection deliberately off (`main.py:633`), still effective on 1.30 (V) | — | B4 |
| 11 | torch `torch.load` (CVE-2025-32434, CVE-2026-24747), sentence-transformers GHSA-jhr6, transformers GHSA-29pf (RCE, fixed 5.3.0) | low: one fixed hub model, no `torch.load` in our code (V); **model fetched from the HF hub with no revision pin** (V, *[R7]*) — pin + offline in B3 | `embeddings.py:55` | B3 (pin), B8 (upgrade) *[R8]* |
| 13 | Next RSC DoS window until W3 | anyone | stays open weeks 3–5 | interim Cloudflare rate-limit/WAF rule *[R9]* |
| 12 | WeasyPrint SSRF/EPS | not reachable: network fetch blocked (`checks.py:82-96`, used at `:2054`), no `src`/`url(` in template, no Ghostscript (V/I) | — | B5 (hygiene) |

**Not reachable, verified, no action beyond normal upgrades:** Next Server Actions advisories (0 `"use server"`), rewrites SSRF / i18n bypass / WebSocket SSRF, Windows-only GHSA-p293, `@sentry/nextjs` tunnel advisory (no `tunnelRoute`), nltk (not imported), bleach (no `<a>`/`formaction` allowed), Starlette Range/StaticFiles/Host advisories, every build-only npm advisory, filelock 3.32.3 (12 advisories, local-lock / Windows only) *[R11]*.

**HTML/XML parsing stack checked against OSV, clean** *[R11]*: lxml 6.1.3, lxml_html_clean, bs4 4.12.3, trafilatura 1.6.3, readability-lxml, html5lib, jusText, htmldate, courlan, defusedxml, Jinja2, youtube-transcript-api, pypdfium2, fonttools, h11, urllib3, cryptography.

## 1. Ground rules for every phase

1. **One phase = one commit (or a short series) = one deploy.** The next phase starts only when the last is live and verified.
2. **Gates before push:** full pytest (`tests/` with Postgres + Redis up, not only `tests/unit`); replay bench for any backend phase that can touch pipeline bytes (B3, B4, B6, B7); `npm run typecheck` + vitest + `npm run build` for web; the **production Docker image builds and boots** (see P0).
3. **A separate verifier** (a fresh agent given the diff and this plan, not the builder's conclusions) checks each phase against its acceptance list before push.
4. **Deploy:** push to `main` → Railway builds from the Dockerfile. A failed build or failed health check leaves the old deployment serving. Post-deploy checks are listed per phase.
5. **Rollback:** no phase has a migration or data change. Railway "redeploy previous" is instant; `git revert` restores `requirements.txt` + `constraints.txt` / `package.json` + lockfile together.
6. Pins move in **both** `backend/requirements.txt` and `backend/constraints.txt`, **edited surgically** — NOT via the header's refresh recipe (`constraints.txt:15-18`: build without `-c`, then freeze), which floats every transitive dependency to that day's latest and defeats one-change-per-phase *[R6]*. Dry-run resolve, then diff the frozen tree: only the intended packages may move.
7. Pre-launch reality: there are no known external users, so deploy windows are not a constraint, but each phase is still watched for 24 h in Sentry before the next big one.

## 2. Phases

### P0 — Safety net (no dependency changes). ~1 session
The analysis found that the existing gates would miss most of the regressions these upgrades can cause. Build the net first.
- **CI builds both production Docker images and boots them** (no push). Today CI never builds an image, installs PyPI torch rather than `+cpu`, and runs only `tests/unit`.
  - Backend image: run **`entrypoint.sh` itself** (alembic + `download_models.py`), assert the log line "Embedding model loaded successfully" — `/api/v1/health/` is liveness only and `warmup_ml_models` swallows load errors (`main.py:69-70`), so a broken torch stack deploys "healthy" *[R5]*. Then exercise pypdf, Pillow and WeasyPrint inside the image.
  - Web image: ~~`node -e "require('sharp')"` (musl binary loads)~~ (sharp removed 2026-12-03, [web dead weight](2026-12-03_web_dead_weight_design.md); CI now asserts it is absent), `node server.js`, GET `/`.
- CI: add `npm run typecheck`; run backend `tests/integration` too.
- ~~HARD BLOCKER before W2 — CI tests the wrong web tree [R3]~~ **Corrected 2026-12-02 (P0 design review): false.** npm inside `web/` installs from the root lock; CI builds Next 14.2.35, as production does. `web/package-lock.json` is stale and only the cache key — P0.1 deletes it. **P0 detail now lives in [P0 design rev 2](2026-12-02_p0_safety_net_design.md), which supersedes this section.**
- **Missing tests** (each named by the analysis as a gap that would let a regression through):
  - multipart POST to `/checks/upload` (authed, unauthenticated, oversize);
  - `Image.open` on real JPEG/PNG/GIF/WebP + a malformed file;
  - real-PDF parse parity (title, author, pages, date) — current test mocks the parse;
  - PDF export through the **production** URL fetcher (current test uses its own copy);
  - Stripe handlers fed `stripe.StripeObject.construct_from(...)` objects, not plain dicts (both legacy and clover shapes);
  - a JSON request with no `Content-Type`;
  - `sentry_sdk.init` with our real options + a captured event's shape (PII scrubbing);
  - one test that runs the real embedding model (marked slow) for dedup/snippet thresholds.
- **Cassette JSON canonicaliser** (`cassette.py:168`: sign `json.dumps(json.loads(body), sort_keys=…)` as today's form): proven a no-op on existing cassettes by a bench run before and after. Unblocks httpx 0.28 later.
- **Supply-chain watch:** enable Dependabot alerts (currently disabled) and add `.github/dependabot.yml` (pip, npm, docker, github-actions; weekly); weekly scheduled CI job running `pip-audit -r backend/constraints.txt`, `npm audit --omit=dev --audit-level=high`, and an OS-package scan of both built images (trivy or grype — covers the cairo/pango/glibc layer nothing scans today), failing loudly. The November advisories went unseen for a month because nothing was watching.
- **CI hardening** *[R9]*: top-level `permissions: contents: read` on both workflows; pin third-party actions by commit SHA; pin both base images by digest (`python:3.12-slim@sha256:…`, `node:22-alpine@sha256:…`) with Dependabot's docker ecosystem bumping them.
- `.gitignore` the untracked `output/` folder (bench logs that name `STRIPE_SECRET_KEY`; no values found) *[R9]*.
- Acceptance: CI green with the new jobs; bench unchanged.
- Deferred, recorded: `pip install --require-hashes` (needs a hash-generating lock tool; revisit with B8).

### W1 — Close the image RCE today. ~30 min, smallest change with the largest effect
- `next.config.js`: `images: { unoptimized: true }` → `/_next/image` returns 404 (`next-server.js:167-169`, V). Closes both RCEs and three image DoS/disk-cache advisories whatever the sharp version. Cost: three local PNGs (146–199 KB) served as-is; the 80 px Clerk avatar loads direct from Clerk (CSP already allows `img-src https:`).
- Can ship **before P0**: it removes code paths rather than changing them.
- Verify in prod: `/_next/image?url=…` → 404; landing page, account tab avatar, product preview render; OG cards unaffected (they use `@vercel/og`, not the optimiser).

### B1a — Day-1 backend bumps (ships before P0). ~1 h
- `brotli` 1.2.0 → 1.2.1; `certifi` → 2026.11.20; `python-multipart` 0.0.18 → 0.0.34. No API changes touch our code (V); Starlette 0.41.3 already imports `python_multipart` (V). Housekeeping bumps (`nltk`, `bleach`, `psycopg2-binary`) move out to B2 *[R4]*.
- Verify: full pytest; health; one live check (exercises evidence fetch → brotli path); a signed-in upload.

### B1b — Pre-auth upload guard + body cap (after P0: it is new request-path code, not a bump) *[R4]*. ~1 session
**✅ SHIPPED 2026-12-03 (`01f3f5f`..`0ae6535`), prod checks 11/11.** The guard described below was not enough on its own: see [B1b design](2026-12-03_b1b_upload_guard_design.md) §1 (the route now authenticates before parsing; Sentry no longer reads bodies).
- **Pure ASGI guard scoped to `/api/v1/checks/upload`:** reject without an `Authorization` header and reject bodies over 7 MB **before** the body is read — check `Content-Length` AND count bytes as they stream (chunked bodies carry no length). Closes the unauthenticated half of hole #3 ahead of B4.
- **CORS is the trap:** the web uploads cross-origin (www → api) and the browser preflight carries no `Authorization`. The guard must **pass OPTIONS through** and be **registered BEFORE the CORS `add_middleware`** (last added = outermost; the `main.py:335` / `mcp_cors.py` lesson) so CORS wraps it — otherwise preflight gets 401 and the guard's own 401/413 lack CORS headers, and web uploads break.
- **App-wide body cap**, also stream-counted, sized above the largest legitimate request: agent `/check` payloads, Stripe (`payments.py:164`) and Svix (`webhooks.py:348`) bodies (small), and the mounted **`/mcp`**, which has no cap until mcp 1.30 (4 MB).
- Tests (pulled forward from P0): authed upload, unauthenticated upload (401, body not read), oversize with and without `Content-Length` (413), **preflight OPTIONS from the web origin (200 + CORS headers)**, error responses carry CORS headers.

### B2 — Untrusted-file parsers. ~1 session
**✅ SHIPPED 2026-12-03 (`9a2020e`..`ae4da72`, live `f92dea3`), prod checks pass.** Corrections and extras (soupsieve 4.1.4, MPO fix, no `Image.open` in `checks.py`): [B2 design](2026-12-03_b2_file_parsers_design.md).
- **Added 2026-12-02 by the P0.5 audit (plan gap):** `soupsieve` 2.10 → 4.0.0 (two HIGH advisories; not reachable today — the backend never calls bs4 `.select()` — but cheap to close). Check bs4 compatibility in the same PR.
- `PyPDF2` → `pypdf` 7.2.0: `from pypdf import PdfReader` at `pdf_evidence.py:126`; keep the 20 MB cap and the parse semaphore. Smoke parity on a generated PDF already matched (V); the new real-PDF test plus the 7.8 MB treaty PDF from 2026-07-23 must match too.
- `pillow` 10.3.0 → 13.0.0: no removed API in use (V). Harden `Image.open(..., formats=["JPEG","PNG","GIF","BMP","WEBP"])` — exactly the accepted upload types (`checks.py:346`, `ingest.py:434`); rev 2 omitted BMP and would have broken BMP uploads *[R2]*.
- Housekeeping bumps moved here: `nltk` 3.10.4, `bleach` 6.4.0, `psycopg2-binary` 2.9.13.
- Verify: image upload → OCR path end to end; a PDF-bearing check in prod logs shows parsed metadata.

### B3 — Remove dead weight (shrinks attack surface and image). ~½ session
- **STATUS: LIVE 2026-12-03 on `6c240d0`** (scope widened by the founder; [design rev 2 + build record](2026-12-03_b3_dead_weight_design.md)). Prod checks pass; see OPEN_WORK.
- **Added 2026-12-02 by P0.5 trivy:** the image also carries pip tooling outside the lock (`setuptools 78.1.0`, `wheel 0.45.1`, `jaraco.context`) with fixable HIGHs: upgrade or remove them in the Dockerfile in the same PR.
- Remove **OpenTelemetry** (all 6 lines + `tracing.py` setup): `get_tracer` never called; no exporter configured (V; confirm `OTLP_ENDPOINT` absent on Railway when logged in).
- Remove **onnxruntime** (never imported, V) → protobuf, grpcio, googleapis-common-protos leave the lock (V), clearing GHSA-7gcm.
- Remove **torchvision** from the Dockerfile and the unused **CrossEncoder** download (`download_models.py:38`) (V) — **and its path in `models_cached()` (`download_models.py:18`)**, or the download re-runs on every boot *[R7]*.
- **Pin the MiniLM model revision** and set `HF_HUB_OFFLINE=1` after the download, so the container never fetches model code from the hub at runtime *[R7]*.
- protobuf also enters via `opentelemetry-exporter-otlp`; both leave in this phase *[R8]*.
- Verify: image size, **prod memory baseline, and Railway build memory** before/after (record all three) *[R9]*; the P0 Docker smoke (embedding model loads); health; one live check.

### B4 — Framework set: FastAPI 0.136.3 + Starlette 1.10.0 + mcp 1.30.0 + uvicorn 0.32.1 + PyJWT 2.15.1 + httpx 0.27.0 → 0.27.2. ~1–2 sessions, highest backend blast radius before Stripe
These move together: Starlette ≥1.3.1 needs FastAPI ≥0.133; mcp ≥1.13 needs uvicorn ≥0.31.1, **httpx ≥0.27.1 (we pin 0.27.0, so httpx moves here — rev 2 wrongly said it "stays")** *[R8]*, pydantic ≥2.11; mcp ≥1.23 needs PyJWT ≥2.10.1 (V). The combined set resolved and ran **4651 passed / 2 failed / 19 errors (all 19 = no local Postgres)** (V). FastAPI capped below 0.137 (router tree), 0.142 (native OTel), 0.147+ (form/body semantics).
Code changes required:
- Missing bearer → **401 instead of 403** (`HTTPBearer`, `auth.py:20`); fix `test_api_keys_endpoint.py:212`. No client branches on 403 (web/mobile/MCP checked, V) — 401 is the correct status.
- `strict_content_type` (0.132) rejects JSON without `Content-Type`: **set `strict_content_type=False` at first** so third-party agent callers are not broken silently; tighten later with a log of offenders.
- Dependencies with `yield` now live until a streaming response ends (0.118): use **`Depends(get_session, scope="function")`** — which ends before the response streams — on `/checks/stream` (`checks.py:396`) **and** on its auth sub-dependency `get_current_user_or_api_key_sse` (`auth.py:408`). `"request"` is the default and changes nothing; rev 2 had it backwards *[R1]*. Without this every SSE check holds a pool connection for 60–120 s. Test: open N concurrent `/stream` calls, assert pool checkouts are released before the streams end.
- Delete `sse_gzip.py`: on Starlette 1.x its override is never called (`send_with_compression`), and Starlette's own `gzip.py` excludes `text/event-stream` including with charset parameters (V, reviewer-confirmed). Use plain `GZipMiddleware`; keep `tests/unit/test_sse_gzip.py` (runs against the real app stack) as the guard. **Prod re-test of the 2026-10-09 edge-timeout fix** *[R10]*: a stream running > 125 s with `Accept-Encoding: gzip` through Cloudflare on both `GET /mcp/` and `/checks/stream`, confirming ping bytes arrive as sent.
- PyJWT: `cache_jwk_set=300` → `lifespan=300` (`auth.py:27`, Skyfire twin) as a tidy-up — `lifespan` already defaults to 300, so behaviour is unchanged (rev 2 called it a bug; it is not) *[R8]*. New strictness (`sub`/`jti`/`kid` must be strings, unknown `crit` rejected) — Clerk tokens comply (I): prove with a real dev token in a test. Rotated Clerk keys may wait up to 30 s before refetch.
- mcp 1.30: `stateless_http`, session manager, server version/website pass through (V); new 4 MB MCP body cap.
- Not yet: converting `CorrelationIdMiddleware` and slowapi off `BaseHTTPMiddleware` (later, separate).
- Verify post-deploy: dashboard sign-in, a full check via SSE (stream completes, no stall notice), `/agent/check` sync + async, hosted `/mcp` initialize → tools/list **without** `notifications/initialized` (the Smithery case), browser preflight from a foreign origin, `/upload`, Stripe webhook receipt (any test event). Bench before push.

### W2 — Web near-term. ~1 session
- **Added 2026-12-02 by P0.5:** `npm audit fix` (no `--force`) also clears five transitive HIGHs not named above (fast-uri, browserslist, nanoid, source-map-js, brace-expansion). trivy sees npm's own bundled deps in `node:20-alpine` (`tar`, `cross-spawn` CRITICAL; pacote, sigstore, ip-address) plus 14 Alpine HIGHs (openssl ×8, busybox, musl, zlib): the Node 22 base bump must take a current Alpine and clear them — re-run trivy to prove it.
- ~~`sharp ^0.35.6`~~ **sharp REMOVED instead, 2026-12-03** ([web dead weight](2026-12-03_web_dead_weight_design.md)): nothing used it once W1 turned the optimiser off. `@sentry/nextjs ^10.78.0`, `postcss ^8.5.34`, `@types/node ^22`; rebuild root lock with **npm 11** (npm 10.9.9 crashes "reading 'edgesOut'"); `npm audit fix` twice, no `--force`.
- **Node 20 (EOL 2026-04-30) → 22** in `web/Dockerfile` (both stages) and `ci.yml:82`. Node 22 is EOL 2027-04-30, so W3 moves to 24.
- Measured result: npm audit 44 (3 crit / 13 high) → 11 (1 crit / 4 high). The remaining runtime critical is `next` itself — version-rule only once W1 is in; real residual = RSC DoS highs, fixed only by W3.
- Verify: Sentry receives a browser event; OG cards render.

### B5 — WeasyPrint 62.3 → 70.0. ~½ session
**Every PDF export fails on 70 as the code stands (V, probed):** `default_url_fetcher` removed (`checks.py:93`); a plain-function fetcher raises `AttributeError: _fail_on_errors`. Rewrite as `URLFetcher(allowed_protocols={"data"}, allow_redirects=False)` (or a subclass). The P0 production-fetcher test is the gate.

### B6 — sentry-sdk 1.45 → 2.77 (not 3.x). ~½ session
- 1.x is unmaintained (no advisories). **Do not take 3.0** (shipped 2026-11-30): it removes `send_default_pii` and its replacement `data_collection` collects more by default — against F-SEC-07.
- Replace deprecated `push_scope` (`exceptions.py:145, 232`; `claim_map_analyzer.py:2415, 2436`); tests using `Hub` (`test_sentry_logging_integration.py:28-43`).
- 2.x auto-enables fastapi/starlette/httpx/redis/sqlalchemy/**mcp** integrations: drop the manual `SentryAsgiMiddleware` (`main.py:498`) to avoid double instrumentation, and check what the mcp integration records about tool arguments (claim text = user content) — disable it if it captures arguments.
- Verify: one deliberate test error lands in Sentry with PII scrubbed; event volume normal for 24 h.

### B7 — httpx 0.27.2 → 0.28.1 (`url_safety` is `app/core/url_safety.py`; `_pool` at :426). ~½ session (after P0's canonicaliser)
No advisories of its own; done for currency. 0.28 encodes JSON compactly (216 → 190 bytes on a sample) — the canonicaliser makes cassettes indifferent (V). `allow_nan=False` now raises on NaN in a request body (I: grep for float payloads). Private `_pool` use at `url_safety.py:425` works on 0.28.1 (V). Bench must be unchanged.

### B8 — Embeddings stack (torch). Design note first (difficulty ≥3)
Live use: claim dedup on every extract (`extract.py:1024 → :1479`), semantic snippets (`evidence.py:863`), warmup (`main.py:63`). Two options:
- **A. Upgrade:** torch ≥2.10+cpu, sentence-transformers 5.6, transformers ≥5.10.1 (also drops nltk). Pin the model revision.
- **B. Slim:** fastembed / onnxruntime + tokenizers with the same MiniLM model: wheel 166 MB → 12 MB, and it removes libgomp thread teams, which were behind the 2026-09-30 thread-exhaustion crash (`embeddings.py:16-26`). Needs threshold parity (dedup 0.85, snippet 0.65) measured, and a backend tag in the Redis cache key (`embeddings.py:176`).
Recommendation: **B**, measured against A on the corpus, with a bench control arm (same settings twice) before attributing any pool change.

### B9 — Stripe 10.8 → 17.1. Two steps, LAST, after a real renewal proves the clover fix
- **Step 1, on 10.8 (no version change):** switch to `stripe.StripeError` / `stripe.SignatureVerificationError` (exist in 10.8, V; `stripe.error` is gone in 13–14); call `.to_dict()` on incoming objects before dict-style access; read the period from `items.data[0]` with a top-level fallback. Affected: `payments.py:149, 174, 202, 333, 381-404, 432, 509-520, 765, 771, 812-817, 947, 987, 1047`, `users.py:704`, ~40 `.get` sites across `payments.py` and `payment_hold.py`. The P0 `StripeObject` fixtures are the gate.
- **Step 2:** bump to 17.1 and pin API `2026-11-18.endive`. Re-run every webhook test; in Stripe, resend a recent `customer.subscription.updated`, `invoice.paid` and a test dispute event to the live endpoint and confirm our rows.

### W3 — Next 16.4 + React 19 + ESLint 9 + Node 24. Design note first; ~3–4 sessions
Next 14 gets no further fixes; Next 15 security support ends 2027-01-31, so go straight to **16** (Active LTS). Compatibility verified: Clerk 6.39.10 (next ^16, react ~19.2.3), Sentry 10.78 (^16), posthog-js, Next 16 bundles sharp ^0.35.5.
Inventory (263 source files): 6 server files read `params`/`searchParams` synchronously (`app/page.tsx`, `dashboard/page.tsx`, `dashboard/check/[id]/page.tsx`, `…/claim/[position]/page.tsx`, `r/[id]/page.tsx` incl. `generateMetadata`, `verify/[id]/page.tsx`); no `cookies()`/`headers()`/`draftMode()`; Clerk `auth()` already awaited; every server fetch sets its cache option explicitly (`/r/` keeps `revalidate: 60`); `api/og/compare` + `api/og/default` stop being static; React 19: one argless `useRef()` (`hooks/use-research-poll.ts`), two test-only fixes; config: `outputFileTracingRoot` top-level, `middleware.ts` → `proxy.ts` (the only auth gate — highest risk), `next lint` removed → ESLint 9 flat config, Turbopack default vs our webpack-only Sentry options (build with `--webpack` or prove source maps), `@vercel/og` → `next/og`, `sentry.client.config.ts` → `instrumentation-client.ts`.
Sessions: (1) codemods + async params + React 19 types + ESLint 9; (2) build, Docker (standalone layout), Sentry/Turbopack, proxy, OG; (3) vitest + typecheck + `verify-page.mjs` on `/`, `/r/<id>`, `/verify/<id>`, signed-in dashboard, OG images → deploy; (4) buffer.

## 3. Order, and how it interleaves with the model deadlines

| When | Security track | Model track (separate approvals) |
|---|---|---|
| Day 1 | **W1** (image RCE), **B1a** (brotli, certifi, multipart); Cloudflare rate-limit rule for the RSC DoS window *[R9]* | gemini-3.8-flash re-measure (~75p, awaiting approval) |
| Week 1 | P0 safety net ([design rev 2](2026-12-02_p0_safety_net_design.md)), B1b, B2, B3, W2 | 3.8-flash string swap + `cost_constants` row before 2027-01-01 price doubling |
| Week 2 | B4 framework set, B5 WeasyPrint, B6 Sentry 2 | OpenAI fallback swap + measure before **2027-01-14** |
| Week 3 | B7 httpx, B8 design + build | |
| After a live renewal | B9 Stripe (step 1 any time; step 2 after proof) | |
| Weeks 3–5 | W3 Next 16 | |

W1 and B1a are ordered before P0 deliberately: W1 is a config flag that removes a route, and B1a is three version bumps with no API change; waiting a week for the safety net costs more than it saves. B1b (new request-path code) and everything after wait for P0 *[R4]*.

## 4. Decisions for the founder (one at a time, in this order)
1. Approve W1 + B1a to build now (no spend).
2. `strict_content_type=False` at B4 (recommended) vs strict from day one.
3. B8: slim to ONNX/fastembed (recommended, needs a measured parity eval — small paid run) vs upgrade torch.
4. B6: stay on sentry-sdk 2.x until 3.x's data-collection defaults are reviewed (recommended).

## 5. Founder-only actions (unchanged from 2026-11-03, still open)
- Roll the live Stripe secret key held in local `backend/.env` (the config guard discards it at startup; it is still on disk).
- Add `charge.dispute.closed` + `charge.dispute.updated` to live webhook `we_1TEtiA`.
- `railway login`, then: prod `pip freeze` vs `constraints.txt`; `TRU8_API_KEY` absent on the API service; `OTLP_ENDPOINT` absent (B3); azp log search.
- AI Studio: confirm request storage is OFF for the Gemini project.
