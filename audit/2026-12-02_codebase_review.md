# Codebase review after the November gap (2026-12-02)

Last local commit 2026-11-02. Origin had two more web commits (`09dc115` SEO link graph 2026-11-09, `9ed52e5` ScrollReveal 2026-11-30), now pulled. CI green; scheduled production health green; API `/health` 200.

Raw audit output (session scratchpad, not durable): `pipaudit.json`, `pa_sev.json`, `npmaudit_root.json`.

## 1. Models: one live problem, three deadlines

Verified on Google's deprecations page + changelog (docs moved to aistudio.google.com) and OpenAI's deprecations page.

| Model | Where | Status | Action / by |
|---|---|---|---|
| `gemini-3.7-flash` | config.py:678 mapping, :797 echo link, :808 cited source, :892 relationship review, :925 originator review; ingest.py:491 | **Retired 2026-10-08. Every call auto-routes to `gemini-3.8-flash`.** Mapping and four review stages have run ~8 weeks on an unmeasured model. The 2026-08-25 recital probe (config.py:681) does not cover it. | Paid re-measure on 3.8-flash (recital probe + held-out relationship/originator evals) → move the string. Founder approval needed for the spend. |
| 3.7/3.8-flash price | cost_constants.py | Doubles 2027-01-01. **No `gemini-3.8-flash` row**, missing from `GEMINI3_FLASH_STANDARD_FROM_2027` → after a string swap telemetry falls back to the flash-lite rate and under-reports. Billing of routed 3.7 calls at 3.8 rates is inferred, not stated. | Add the row with the swap. Decide the Jan cost before 2026-12-31. |
| `gemini-3.8-flash` thinking | google_ai.py | Accepts `low/medium/high` only; `minimal` errors. Our floor is `low`, so it works, but the zero-thought latency lever is gone. | Watch stage timings. |
| `gemini-3.5-flash-lite` | GOOGLE_LLM_MODEL, DISTIL_MODEL | GA, no shutdown announced. | None. |
| `gpt-4o-mini-2024-07-18` | config.py:365/401/432; hard-coded claim_selector.py:176, extract.py:745, article_classifier.py:999, query_answer.py:23 | **Shuts down 2027-01-14** (announced 2026-10-14). Fallback path only. | Replace (`gpt-6-luna` named successor) + measure before 14 Jan; remove the hard-coded strings. |
| `gpt-4o`, bare `gpt-4o-mini` | config.py:658/662; evidence_classifier.py:881, ingest.py:563, workers/pipeline.py:59 | Dated snapshots die 2027-01-14; bare aliases not listed (inferred same). | Same swap. |
| `text-embedding-004`, `gemini-2.5-flash` | scripts/ab/prerank.py:22; probe scripts | Dead / routed to 3.5-flash-lite since 2026-12-01. | Probe scripts now measure the wrong model — fix before reusing them. |

Other Google changes since October: new paid projects store requests by default (`store=true`) from 2026-10-26 — existing projects keep their setting, confirm ours in AI Studio; Gemini 4 family GA (Oct–Nov, $1.50–4.00/M input); `xhigh` thinking level; Search grounding on 3+ moved to a monthly free quota. Unverified: whether prod responses report `modelVersion` 3.8 (a stored response or log would show it for free); whether 3.x will start rejecting the `temperature` we still send (google_ai.py:281/402).

## 2. Dependencies

Pins checked in `backend/constraints.txt`.

**Fix now (reachable, small bumps):**
- `brotli==1.2.0` → 1.2.1 — critical decoder OOB write; httpx decodes brotli on every evidence fetch from arbitrary sites.
- `pillow==10.3.0` → 13.0.0 — 4 critical / 47 high; `ingest.py:391` decodes user uploads. Major jump: run tests.
- `certifi==2026.7.22` → 2026.11.20 — compromised emSign roots.
- `mcp==1.12.4` → 1.30.0 (+ `httpx` 0.28.1, `PyJWT` 2.15.1, clears 8 PyJWT advisories) — 7 high; the API still runs the mcp the published package floor (≥1.21.1) excludes.
- `python-multipart==0.0.18` → 0.0.34 — 6 high DoS.
- `nltk` 3.10.3 → 3.10.4.
- Web: Next 14.2.35 is the final 14 release (3 critical / 9 high). The two image-optimiser RCEs are mitigated by sharp ≥0.35.5; `/_next/image` serves Clerk avatars. `npm install --workspace=web sharp@^0.35.6 @sentry/nextjs@^10.78.0 postcss@^8.5.34 && npm audit fix --workspace=web`.

**Plan (majors):** Next 15.5/16 + React 19 (clears 26 advisories) · **Node 20 is EOL since 2026-04-30** (`web/Dockerfile`, `ci.yml:82`) → 22/24 · PyPDF2 (deprecated, parses untrusted PDFs at `pdf_evidence.py:126`) → pypdf · FastAPI/Starlette 1.x · sentry-sdk 1.45 → 3.x · OpenTelemetry (holds protobuf 4.x) · stripe 10 → 17 (careful: clover webhook work) · torch/transformers `torch.load` flaws (low exposure: no untrusted model files).

Unverified: sharp 0.35 on Next 14, Pillow 13 on our code (nothing built). Dependabot alerts are disabled on the repo.

## 3. Has anybody used it?

Not answerable without the production database (Railway CLI logged out).
- Sentry: 0 backend issues in 30 days; 2 one-off frontend errors (Clerk script load on /developers 12-01; a scraper on /pricing 11-26). Tracing and replays are off, so Sentry holds no traffic data.
- PyPI `tru8-mcp`: 190 Oct / 300 Nov downloads — includes mirrors, bots and our own scheduled monitor; not a user signal.
- New `backend/scripts/usage_report.py` (read-only; excludes `ADMIN_EMAILS`; masks emails): sign-ups, checks by route and month, top users, subscriptions, agent spend, API keys, heard-about. Unit test compiles every query for Postgres; not yet run against a real DB. Run: `railway ssh "python -m scripts.usage_report"` after it is deployed.
- PostHog (funnel + heard-about, live since 2026-10-02) needs the founder's own login.

## 4. Still open from 2026-11-02

The live Stripe secret key is still in local `backend/.env` (config discards it at startup, but it has not been rolled). Dispute webhook events, `railway login` checks: unchanged.
