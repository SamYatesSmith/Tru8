# P0 — Safety net: design (2026-12-02, rev 3 — READY TO BUILD)

Parent: [security fix plan](2026-12-02_security_fix_plan.md) §2 P0. Purpose: before any dependency phase from B1b on, make the gates able to see the regressions those phases can cause.

> **Rev 3 also carries *[V6]*:** Claude ran the designed pip-audit input for real — torch is now visible (167 advisories / 15 packages), but pip-audit emits no severity, so the audit design was corrected (severity via GHSA lookup; package+version allowlist entries).
>
> **Rev 3 = rev 2 after the reviewer's re-check** ("ready to build: no" on three small items — lockfile guard red on day one, `test_jsonb_migration` probe runs at import, pip-audit input lines — plus two partials; all applied and marked *[V#]*, each verified by Claude against the repo). F3–F6, F8–F12 confirmed correctly applied.
>
> **Rev 2 = rev 1 after independent design review** (verdict "sound with changes", 12 findings, all applied; marked *[F#]*). The review overturned one premise: **CI already builds the root-lock tree** — run 46921157245 prints `▲ Next.js 14.2.35`; npm run inside `web/` walks up to the workspace root and installs from the root lock; `web/package-lock.json` is only the cache key (already recorded in `audit/2026-10-07_code_quality_baseline.md:102`). The security plan's *[R3]* "hard blocker" and issues-log #7 were wrong and are corrected. Re-verified by Claude against the CI log before this revision.

P0 adds tests and CI; it changes **one** piece of application code — extracting the Sentry init options into a function so a test can exercise the real options *[F7]*. No dependency or runtime behaviour changes.

## Facts (checked 2026-12-02)
- `ci.yml`: push/PR to `main` only; backend runs `tests/unit` (4,674 of 4,937; not run in CI: 158 root-level, 46 integration, 40 performance, 19 e2e); frontend `npm ci` in `web/` (resolves the root lock), vitest, build; no typecheck. `pytest-timeout` is not installed, so `timeout = 300` in `pytest.ini` does nothing *[F10]*.
- Reviewer ran all 263 non-CI tests locally: 208 pass, 25 skip, 11 fail (Redis refused), 19 error (Postgres auth) — every failure a missing service, none a code fault *[F10]*. `test_jsonb_migration` (8 tests) will skip on a fresh CI database because its probe write needs tables *[F10]*.
- Railway deploys both services on push to `main`, in parallel with CI; neither `railway.toml` sets a branch. Booting with `ENVIRONMENT=production` and dummy secrets is accepted (`config.py:49-63`); Sentry skipped without a DSN; rate-limit storage needs Redis *[F-confirmed]*.
- `embed_text` returns zeros on an encode failure and reads the Redis cache first, so "[STARTUP] Embedding model loaded successfully" proves load, not inference *[F4]*. `entrypoint.sh` swallows "Base table setup failed" *[F4]*.
- `test_pdf_report_render.py:296` skips on `OSError` — missing native libs would turn into a silent skip *[F5]*. WeasyPrint swallows fetcher exceptions *[F5]*.
- Stripe handlers call the SDK (`retrieve` at `payments.py:332, 490, 618-625, 650, 797`; `payment_hold.py:107, 144, 152`) *[F6]*.
- Sentry init runs inline at import (`main.py:487-500`); `SentryAsgiMiddleware` only in production/staging; the scrubbers are already unit-tested (`test_sentry_query_scrub.py`) *[F7]*.
- pip-audit cannot see torch: `constraints.txt` excludes torch/torchvision *[F2]*.
- GitHub: repo public, admin available, no branch protection, default workflow token already read-only; secret scanning + push protection ON; Dependabot alerts/updates, private vulnerability reporting OFF; `sha_pinning_required` false.
- Cassettes store responses keyed by a request-body hash; request bodies are not stored.

## Scope
- **Moved out:** cassette canonicaliser → B7 (its proof needs a bench run with the DB up); B1b guard tests → B1b; B4 SSE pool test → B4.
- **Not covered by P0, stated plainly** *[F-end]*: the replay bench remains a **local** gate for B3, B4, B6 and B7. CI cannot run it.

## Working method
`ci.yml` and `images.yml` gain a `ci/**` push trigger (permanent). Each slice is pushed to `ci/p0-<n>`, iterated to green, then fast-forwarded onto `main`. Pushing `ci/**` deploys nothing: confirmed 2026-12-02 via `railway environment config` — one environment (`production`), no PR environments, no branch in either `railway.toml`. Jobs get `timeout-minutes`.

## Slices

### P0.1 — Frontend CI: typecheck, correct cache key, one lockfile
- Add `npm run typecheck` before build (`tsc --noEmit` passes locally with and without `next-env.d.ts`).
- Cache key → root `package-lock.json`.
- Delete the stale workspace lockfiles **`web/package-lock.json` and `shared/package-lock.json`** — both folders are npm workspaces (root `package.json` → `["shared","web"]`), so npm ignores them; `web/`'s is read only by the cache key *[V1]*. `mobile/package-lock.json` stays: mobile is not a workspace.
- Guard: CI fails if any tracked `package-lock.json` sits **inside a workspace folder** (the workspace list is read from the root `package.json`) *[V1]* (replaces rev 1's tautological version guard and rev 2's "more than one", which `mobile/` would have turned red on day one).
- Accept: green on `ci/p0-1`; build log shows `Next.js 14.2.35`; a scratch commit re-adding `web/package-lock.json` turns the guard red.

### P0.2 — Backend CI runs the whole suite
- `pytest tests/` with the Postgres + Redis services; job `timeout-minutes` *[F10]*.
- **CI Postgres 16 → 18** to match production (`railway environment config`: `postgres-ssl:18`; Redis is `7-alpine` in prod, CI `redis:7` — fine). The image smoke (P0.4) uses the same versions. Found by Claude after the review (issues log #17). Reviewer-checked: prod already runs PG18 with asyncpg 0.29, no test pins 16, and volume-less service containers avoid PG18's new data-directory layout *[V5]*. **`docker-compose.yml` → `postgres:18-alpine` in the same slice** so the local gate matches CI and prod *[V5]* (local data volume: a fresh volume is needed for a major-version change — note it in the commit; local data is disposable).
- `test_jsonb_migration`: its DB probe and `skipif` run at **import/collection time** (`test_jsonb_migration.py:13-50`), so a fixture-level `create_all` comes too late *[V2]*. Move the probe into a fixture that creates the tables in a **throwaway schema** (the pattern `test_research_operations.py` already uses, so nothing is written into the shared `public` schema), and make the tests depend on it. If that is not small, list the 8 as expected skips with the reason in the test.
- Any other skip added carries a written reason in the test and is listed in the commit message.
- Accept: green; total run/skip counts recorded before and after.

### P0.3 — Tests that pin today's behaviour where upgrades will bite
Each passes on current pins, names the phase it guards in its docstring, and **fails rather than skips when `CI=true`** wherever a native library could be missing *[F5]*.

| Test | How (from the review) | Guards |
|---|---|---|
| Upload contract | Through `main.app`; `get_current_user` overridden **and** an `Authorization` header sent (so B1b's header guard can't break it for the wrong reason); local storage backend with `chdir` to tmp; Redis for `register_upload`; limiter reset. Cases: signed-in PNG accepted; unauthenticated **rejected (401 or 403)** — B4 changes 403→401; > 6 MB → 413 *[F8]* | B1b, B4 |
| Image formats | Real JPEG/PNG/GIF/BMP/WEBP + one malformed file through the ingest upload path | B2 |
| PDF metadata | Generated PDF → `pdf_evidence` parse, no mock | B2 |
| PDF export, production fetcher | Real `_block_pdf_network_fetch` wiring; **spy on the fetcher + a socket block** prove the external `<img>` is never fetched (absence of an error proves nothing — WeasyPrint swallows fetcher errors); `data:` image renders *[F5]* | B5 |
| Stripe webhooks | `POST /webhook` with a payload **signed locally under a test `whsec`** (pins `construct_event` and `stripe.error.SignatureVerificationError`, `payments.py:174`); every SDK `retrieve` stubbed to return `StripeObject.construct_from(...)`; legacy and clover shapes *[F6]* | B9 |
| JSON without Content-Type | Through `main.app` (B4 sets `strict_content_type` on the app); endpoint `/api/v1/waitlist` with the email send patched (or `/agent/check` with auth overridden) → accepted today *[F8]* | B4 |
| Sentry options | Extract the init kwargs into `build_sentry_options()` (the one application change) — **including the integrations list and both hooks** (`before_send` and the breadcrumb/transaction hook as wired) *[V4]*. Test: `sentry_sdk.init(**opts, transport=<stub>)`, then send a request **through `SentryAsgiMiddleware` wrapping a tiny ASGI app** (a `capture_message` event carries no request data, so it cannot show PII scrubbing) *[V4]*; assert cookies/auth headers/emails/query secrets are scrubbed; **restore the previous global client in teardown** *[V4]*. **No `Hub`** (removed in sentry-sdk 2.x; `test_sentry_logging_integration.py:39` needs the same change in B6) *[F7]* | B6 |

### P0.4 — Build and boot the real images (`images.yml`)
Path-filtered workflow (`backend/**` → backend; `web/**`, `shared/**`, `package*.json` → web); push to `main` + `ci/**`, PRs, `workflow_dispatch`; plain `docker build`; `timeout-minutes`. **No `cancel-in-progress` on `main`** *[F3]*.
- **Backend image:**
  1. Boot the image's own `ENTRYPOINT` (`ENVIRONMENT=production`, dummy secrets, Postgres + Redis services, host network). Wait ≤ 300 s for `/api/v1/health/` 200.
  2. Logs must contain "Alembic stamped to HEAD"; must NOT contain "Migration failed", "Base table setup failed", "Embedding model warmup failed", "Error downloading models" *[F4]*.
  3. **Boot a second time against the same database** — production runs the `alembic upgrade head` path, not create_all + stamp; it must reach health with no migration error *[F4]*.
  4. `docker exec backend/scripts/image_smoke.py`: `SentenceTransformer.encode` **directly** (bypassing the service's zero-on-failure and the Redis cache) — vectors have norm ≈ 1 and a paraphrase scores closer than an unrelated sentence *[F4]*; parse a generated PDF via `pdf_evidence`; `Image.open` each accepted format; render a PDF through the production fetcher; decode a brotli body through httpx. Non-zero exit on any failure.
  5. Model download gets one retry inside the smoke before failing, so an HF hiccup does not block every deploy once "Wait for CI" is on *[F3]*.
  6. `docker run --entrypoint pip <image> freeze` → saved as a job artifact (feeds P0.5's audit of torch, *[F2]*).
- **Web image** (`docker build -f web/Dockerfile .` from the repo root *[F9]*), run with a dummy `CLERK_SECRET_KEY` at runtime (`clerkMiddleware` runs on `/`) *[F9]*:
  - `GET /` → 200; `/_next/image?...` → **404** (W1 regression guard); a static PNG → 200;
  - signed-out `/dashboard` → redirect to `/?auth_redirect=true` (the middleware is the only auth gate and W3 renames it) *[F9]*;
  - `/api/og/default` → 200 `image/png` *[F9]*;
  - informational: whether `sharp` is in the standalone output. *(2026-12-03: now a guard — the image must carry no sharp or libvips; [web dead weight](2026-12-03_web_dead_weight_design.md).)*
- **Mutation proof, once, on the branch:** model download forced to fail → backend smoke red; `unoptimized` removed → web smoke red; `embed` monkeypatched to zeros → inference check red. Scratch commits dropped before merge.

### P0.5 — Supply-chain watch
- **Enable via API:** `PUT /repos/{o}/{r}/vulnerability-alerts`, `PUT …/automated-security-fixes`, `PUT …/private-vulnerability-reporting`. Add `SECURITY.md` (report privately via GitHub).
- `.github/dependabot.yml`: `npm` (`/`), `docker` (`/backend`, `/web`), `github-actions` (`/`) weekly, minor+patch grouped, open-PR limit 5. **pip: version-update PRs set to 0** — they would bump `requirements.txt` without `constraints.txt` and break plan rule 6; pip stays on security alerts only *[F11]*.
- `audit.yml` (weekly + `workflow_dispatch`):
  - Python input = `backend/constraints.txt` **plus explicit `torch==2.5.1` and `torchvision==0.20.1` lines** (the Dockerfile's pins, read from it by the job so they cannot drift), so torch is visible *[F2]*. Not the image freeze: `images.yml` only runs on backend changes and artifacts expire, and the freeze carries a direct-URL `en_core_web_sm @ https://…` line (rejected with `--disable-pip`) and `+cpu` local suffixes that can defeat OSV matching *[V3]*. The job strips URL lines and `+local` suffixes defensively anyway. `pip-audit -r <input> --no-deps --disable-pip` (no venv build).
  - npm: `npm audit --omit=dev --json`, GHSA taken from `vulnerabilities[*].via[*].url` (some `via` entries are plain strings) *[F2]*.
  - **Proved by a real run (2026-12-02, Claude):** with this input pip-audit reports **167 distinct advisories across 15 packages, torch included** (`PYSEC-2025-41` = CVE-2025-32434 = GHSA-53q9-r3pm-6pq6). It also showed that **pip-audit output carries no severity** (fields: `id`, `aliases`, `description`, `fix_versions`) *[V6]* — rev 2's "severity floor of HIGH" was unimplementable as written.
  - **Severity** *[V6]*: for each Python advisory, look up its `GHSA-*` alias on OSV and read `database_specific.severity`; an advisory with no GHSA alias or no rating counts as HIGH (fail-safe). npm audit reports severity natively.
  - **Allowlist shape** *[V6]* — `.github/vuln-allowlist.yml`, two kinds of entry, each with reason, plan phase and review-by date:
    - **package + exact pinned version** (e.g. `pillow 10.3.0 → B2`): accepts any advisory on that version until review-by. Used for packages the plan already schedules; 167 advisories collapse to ~15 rows. When the pin moves, the entry stops matching, so the new version is judged from scratch.
    - **single advisory** (matched on id OR any alias *[F2]*): for one-off accepted risks.
  - Fails on any HIGH/CRITICAL advisory not covered, or on any entry past its review-by date.
  - Trivy on a `docker save` tarball (`--input`), not via `docker.sock` *[F11]*; `--ignore-unfixed`, HIGH/CRITICAL; **report-only** for the first month.
- Accept: `gh api` shows the three settings on; first run green with the seed; deleting one allowlist row (scratch) turns it red; torch advisories appear in the run's report; a review-by date set in the past (scratch) turns it red.

### P0.6 — CI hardening + hygiene
- Top-level `permissions: contents: read` on every workflow.
- Pin every action by full commit SHA (tag in a comment) and **enforce with the repo setting `sha_pinning_required`** (`PUT /repos/{o}/{r}/actions/permissions`) rather than a grep *[F12]*.
- Pin `python:3.12-slim` and `node:20-alpine` to their **multi-arch index digests** *[F12]*. Trade-off stated plainly: today every build pulls the freshest base (OS patches arrive automatically, unreviewed); after pinning, OS patches arrive only when a Dependabot docker PR is merged *[F12]*. Accepted because changes become visible and tested, and Dependabot proposes them weekly.
- `.gitignore` the untracked `output/` folder.
- Accept: CI + images green on the pinned digests; the repo setting reads true.

## "Wait for CI" (Railway) — founder action, with its real behaviour *[F3]*
From docs.railway.com/guides/github-autodeploys: Railway waits for **every** GitHub Actions workflow run on the commit and judges each run as a whole. Any failed run skips the deploy **for both services** — so a web-only image failure also holds the backend. A cancelled run blocks unless another workflow on that commit succeeded. Requires accepting Railway's updated GitHub permissions. Consequences for this design: no `cancel-in-progress` on `main`; the model download retries; the weekly `audit.yml` runs on schedule, not on push, so it never blocks a deploy. **Turn it on after P0.4 is green on `main`**, not before, or a teething failure in the new workflows blocks every deploy.

## Order
P0.1 → P0.2 → P0.3 → P0.4 → P0.5 → P0.6, then "Wait for CI". P0.1 and P0.5's GitHub settings are independent and can go first.
