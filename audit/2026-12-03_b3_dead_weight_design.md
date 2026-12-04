# B3 — Remove dead weight; bake the model into the image: design (rev 2, 2026-12-03)

Plan: [security fix plan](2026-12-02_security_fix_plan.md) §B3, **scope widened 2026-12-03 (founder: "We absolutely MUST NOT allow unused leeches")** by a sweep of every direct requirement (issues log #43–44). Process as B1b/B2: design → independent review → `ci/b3-dead-weight` branch → tests → CI green (real image) → independent verifier → founder approval → fast-forward `main`.

**Rev 2** applies the independent review (approve with changes, R1–R12 in §8). The big ones: the anti-leech guard maps imports through each distribution's RECORD (rev 1's top-level mapping could not see OpenTelemetry at all, R1); extras are leeches too (R2); and #28 is **moved, not fixed** (R5).

## 0. Code facts (read 2026-12-03, `main` = `bed16c4`)

| # | Fact | Where |
|---|------|-------|
| C1 | **OpenTelemetry runs in production and goes nowhere** (#43). `setup_tracing(app)` runs at import; with no `OTLP_ENDPOINT` and `ENVIRONMENT=production` it builds a TracerProvider with no exporter, adds `FastAPIInstrumentor` (a span per request) and globally instruments httpx (a span per outgoing call), all discarded. `get_tracer` has no caller. Only other references: `config.OTLP_ENDPOINT`, `.env.example:78`. Railway has no `OTLP`/`OTEL` variable (OPEN_WORK, 2026-12-02). | `app/core/tracing.py`, `main.py:26,279-280`, `config.py:200-202` |
| C2 | **onnxruntime:** no import anywhere; sentence-transformers 2.3.1 has no ONNX backend. Brings `flatbuffers`, `coloredlogs`, `humanfriendly`, and `protobuf` (shared with OTel; GHSA-7gcm). | grep; `pip show` |
| C3 | **spaCy + `en_core_web_sm` + tldextract** (#44): no use in app, scripts, main.py, alembic, tru8_mcp or tests. spaCy's last import went with `42ef347`; tldextract's with `cdc2038`/`4bb0609`. | grep; git log -S |
| C4 | **torchvision:** installed only by the Dockerfile; absent from the local venv and from CI's install, where the whole suite passes. transformers names it only in optional availability checks. **`.github/scripts/vuln_audit.py` REQUIRED a torchvision pin in the Dockerfile** and three tests asserted it: removing it unpatched breaks the weekly audit. | Dockerfile:26-29 |
| C5 | **One model is used:** `all-MiniLM-L6-v2`, loaded lazily by `EmbeddingService` and warmed at startup (`main.py:62-71`). `download_models.py` also downloaded `cross-encoder/ms-marco-MiniLM-L-6-v2`, which nothing loads. `entrypoint.sh` ran the download on EVERY boot because `models_cached()` checks `$HF_HOME/hub` while sentence-transformers 2.3.1 caches under `$SENTENCE_TRANSFORMERS_HOME` (#27); an HF outage at boot is swallowed (exit 0) and the model loads lazily on first use. | `scripts/download_models.py`, `entrypoint.sh` |
| C6 | **Model revision:** the hub's `main` for `sentence-transformers/all-MiniLM-L6-v2` is `1110a243fdf4706b3f48f1d95db1a4f5529b4d41`, last modified 2026-06-01, i.e. what every prod boot since then has downloaded. Pinning it changes nothing that runs. ST 2.3.1 accepts `revision=` and forwards it to every hub call; a short name gets the `sentence-transformers/` prefix. huggingface_hub 0.36.2: with a 40-hex revision under `HF_HUB_OFFLINE=1` it loads from cache with no network; without a revision it needs `refs/main` and fails offline. | HF API; reviewer read |
| C7 | **A volume over `/app/models` cannot be ruled out from the repo:** `images.yml` mounts one there "like Railway's", and a dashboard volume is invisible in git. A model baked under `/app/models` could be shadowed by it. | `image_boot.sh:42` |
| C8 | **pip tooling (trivy, P0.5):** `setuptools 78.1.0` (CVE-2025-47273 HIGH) with vendored `jaraco.context 5.3.0` and `wheel 0.45.1`. setuptools is a RUNTIME dependency of torch on Python ≥3.12, so it stays. **setuptools 84.2.1 vendors `jaraco_context 6.1.0` and `wheel 0.46.3`** (read from its wheel). | trivy log, audit run 46965752678 |
| C9 | **Lock closure** (scratchpad `b3_closure.py`, markers evaluated for Linux; a control run with nothing removed reports nothing): with the extras split (R2), **51 lock entries leave** — the 42 of rev 1 (`asgiref backoff blis catalogue cloudpathlib coloredlogs confection cymem flatbuffers googleapis-common-protos grpcio humanfriendly importlib-metadata murmurhash onnxruntime` + 14 `opentelemetry-*` + `preshed protobuf requests-file smart-open spacy spacy-legacy spacy-loggers srsly thinc tldextract wasabi weasel zipp`) plus `annotated-doc markdown-it-py mdurl pygments rich shellingham typer` (`mcp[cli]`) and `watchfiles websockets` (`uvicorn[standard]`). | |
| C10 | Allowlist: the `protobuf 4.25.9` row (phase B3) retires. Rows for torch/transformers/sentence-transformers say "B3 pins the revision + offline" (mitigation); they stay for B8. | `.github/vuln-allowlist.yml` |
| C11 | The B1b middleware-order test asserts relative order only, so OTel's layer leaving changes nothing (`test_request_guard.py:400`). | |
| C12 | **Extras** (R2): `mcp[cli]` installs typer + rich (a CLI we never run); `uvicorn[standard]` installs watchfiles (`--reload` only) and websockets (no WebSocket route), plus httptools and uvloop which uvicorn's `auto` settings DO use, and python-dotenv/PyYAML, which stay in the lock through pydantic-settings and huggingface_hub/transformers (corrected by the verifier; the exact lock==image match confirms it). `PyJWT[crypto]` is needed (cryptography for RS256/ES256 JWKS). | `pip show`, METADATA |

## 1. Corrections to the plan
- OTel is not inert (C1): removing it also removes per-request and per-outgoing-call work.
- The audit script hard-requires torchvision (C4): the plan's "remove torchvision" needs `vuln_audit.py` and its tests changed in the same commit.
- Baking under `/app/models` is unsafe while a volume may sit there (C7): bake under `/opt/tru8-models`.
- Scope widened by #44 (spaCy, model, tldextract) and by the extras (C12).
- **#28 is moved, not fixed (R5).** GitHub Actions has no layer cache and Railway's builder may not either, so every image build downloads the model. What changes is WHERE an HF outage lands: before, at prod boot, silently (the app reported healthy and degraded on first use); now, at build, loudly — the build fails, Railway keeps the previous deploy live, and CI goes red. Three attempts with back-off soften a blip. With Railway's "Wait for CI" on, an HF outage blocks deploys until HF is back: a visible, safe failure, which is the point. A mirror (our own bucket) is B8's business if it ever bites.

## 2. Design
1. **`requirements.txt`:** delete `onnxruntime`, `spacy`, `en-core-web-sm`, `tldextract`, the six `opentelemetry-*` lines. `mcp[cli]` → `mcp`. `uvicorn[standard]==0.27.0` → `uvicorn==0.27.0` + `httptools==0.8.0` + `uvloop==0.23.0; sys_platform != "win32"` (the two parts it uses, at today's versions). **`constraints.txt`:** delete the 51 entries (C9); header: the B3 line, the lock-equals-image check, and exclusions now "torch and setuptools (both pinned in the Dockerfile)".
2. **Code:** delete `app/core/tracing.py`; drop its import and call in `main.py`; drop `OTLP_ENDPOINT` from `config.py` (Settings has `extra="ignore"`, so an old env key is harmless) and `.env.example`.
3. **One home for the model identity:** `app/core/ml_models.py`, **stdlib only** (R4: the Dockerfile copies it into the bake layer before the app exists), with `EMBEDDING_MODEL = "all-MiniLM-L6-v2"` (same string as today, so nothing keyed on it changes) and `EMBEDDING_MODEL_REVISION = "1110a243…"`. `EmbeddingService`, `scripts/download_models.py` and `scripts/image_smoke.py` import both.
4. **`scripts/download_models.py` becomes build-time only:** puts the backend on `sys.path` itself (R4), downloads the pinned model (3 attempts, 15 s/30 s back-off), exits non-zero on failure. CrossEncoder and `models_cached()` deleted.
5. **Dockerfile:**
   - torch line: `torch==2.5.1+cpu` only (torchvision gone); then `pip install setuptools==84.2.1` (C8).
   - `ENV HF_HOME=/opt/tru8-models/hf SENTENCE_TRANSFORMERS_HOME=/opt/tru8-models/st` (deprecated `TRANSFORMERS_CACHE` dropped); `COPY` only the two package `__init__.py`, `ml_models.py` and the download script; `RUN` the download as root, `rm -rf $HF_HOME/xet` (R9), `chmod -R a+rX`, `du -sh` into the build log. Root-owned, read-only to the `tru8` user. Placed BEFORE `COPY . .` so code changes reuse the layer.
   - Then `ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1`, and a `RUN python -c` load + encode (shape 1×384) under offline mode: the build fails if the baked model cannot load without the network.
   - Drop `mkdir /app/models` and the three old model `ENV`s.
6. **`entrypoint.sh`:** drop the download at boot.
7. **`vuln_audit.py` (R7):** require torch **and setuptools** pins (setuptools ships outside the lock and once carried a HIGH); read torchvision if present. Tests: losing torch fails; losing setuptools fails; torchvision optional; the real Dockerfile yields torch + setuptools and no torchvision.
8. **Allowlist:** delete the `protobuf 4.25.9` row; header drops `opentelemetry-api`.
9. **Anti-leech guard (new, founder rule) — `tests/unit/test_requirements_used.py` (R1, R2):**
   - Every applicable requirement (markers evaluated) must be installed (fail otherwise: it cannot be judged), and must be imported by our code OR listed in `INDIRECT` with its reason (asyncpg, psycopg2-binary, python-multipart, uvicorn, httptools, uvloop, pydyf, scikit-learn).
   - **Imports are credited by full dotted path against each distribution's RECORD, longest prefix first.** `from a.b import c` counts `a.b` and `a.b.c`. This is what lets a namespace package (`opentelemetry.*`) be judged per distribution.
   - Every extra must be in `EXTRAS` with its reason (`PyJWT[crypto]` only).
   - No stale `INDIRECT`/`EXTRAS` entries; nothing in `INDIRECT` that our code imports.
   - **Known limits (stated in the test):** an import inside a dead module or a `try/except ImportError` still counts as use — that is exactly how OTel's six packages stayed: `tracing.py` imported them and did nothing useful. The guard catches "installed, never imported"; "imported, useless" needs a reading like #43's. The transitive side is covered by I1.
10. **`images.yml` (+ `image_boot.sh`):**
    - Boot 1: drop "All models downloaded successfully!". **Always forbidden: "No sentence-transformers model found"** (R8 — ST prints it when the model is missing and silently builds a mean-pooling model without normalisation); replaces "Error downloading models". No generic "Downloading" ban (R8: `pdf_evidence` prints it). Keep the `/app/models` volume mount: it now proves a leftover volume cannot interfere.
    - "Model cache layout" → "Baked model layout": `du -sh /opt/tru8-models/*`, the `models--*` dirs, `HF_HUB_OFFLINE`.
    - **I1 lock = image (R10):** `.github/scripts/lock_matches_image.py` compares `constraints.txt` with the image's `$LOGS/pip-freeze.txt` (already captured), names canonicalised: any package in the image the lock lacks, any lock pin the image lacks, or any version difference fails; torch and setuptools are checked against the Dockerfile's pins (`2.5.1+cpu`, `84.2.1`) and must not appear in the lock; a direct-reference line in the freeze fails closed.
    - **I2 no network (R3):** `docker run --rm --network none --env-file "$RUNNER_TEMP/api.env" --entrypoint python $IMAGE -m scripts.image_smoke embedding`.
    - **Image size** and **container memory after boot** (`docker stats --no-stream`, R11) printed. Both land first in a baseline commit (`25fe112`) so the "before" is measured on today's image.
11. **`image_smoke` `embedding`:** loads with the pinned revision, no retry; its line reports the revision and `HF_HUB_OFFLINE`.

## 3. Tests
- **T1** `test_requirements_used.py` (4 tests). Passes on the B3 tree. **Mutation, run 2026-12-03 against `main`'s requirements.txt with `main`'s tracing.py counted as code:** flags `en-core-web-sm onnxruntime opentelemetry-exporter-otlp opentelemetry-instrumentation-sqlalchemy spacy tldextract`, and the extras test flags `mcp[cli]` and `uvicorn[standard]`. The other four OTel packages pass only because tracing.py imports them — the stated limit; deleting tracing.py is what retires them. A unit test pins the namespace behaviour.
- **T2** `test_b3_model_pin.py`: the revision is 40-hex; `ml_models` imports nothing; `EmbeddingService.initialize` calls `SentenceTransformer(EMBEDDING_MODEL, revision=EMBEDDING_MODEL_REVISION)` (patched constructor, no download); the build script imports the same pin and has no CrossEncoder; the entrypoint no longer downloads; the Dockerfile sets offline AFTER the bake and BEFORE `COPY . .`, and has no torchvision.
- **T3** `vuln_audit` tests updated (C4, R7): 35 pass.
- **T4 (R12)** no file in our code mentions `opentelemetry` and `tracing.py` is gone. (Rev 1's "after `import main`, not in `sys.modules`" was trivially true once the package is uninstalled; the source check also catches a re-add while the package is still installed locally.)
- **T5** `test_lock_matches_image.py` (8 tests): exact match passes; orphaned lock pin, unlocked image package, version drift, Dockerfile-pin drift all fail; names canonicalised; a direct reference refused; the real lock and Dockerfile parse.
- **I1/I2** in `images.yml` (above), plus the existing boot, alembic, image-smoke and request-guard steps.
- Full backend suite (CI, Postgres 18).

## 4. Measurements (plan R9)
- **Image size and container memory:** before = baseline commit `25fe112` (adds only the prints); after = the B3 commit.
- **Prod memory:** container `memory.current` (cgroup) and the uvicorn RSS via `railway ssh`, read-only, just before the push and ~10 min after (founder approval asked with the deploy).
- **Railway build memory:** not readable from the CLI; reported as not measured unless the founder reads it from the dashboard.

## 5. Prod verification (free)
Before the push (R6), read-only: Railway variable NAMES only (`HF_HOME`, `SENTENCE_TRANSFORMERS_HOME`, `TRANSFORMERS_CACHE`, `HF_HUB_OFFLINE`) — a service variable would override the image's `ENV` and point the app at an empty folder. After: health on the new commit; `railway ssh`: `HF_HUB_OFFLINE=1` set, `python -m scripts.image_smoke embedding pdf_parse images html` passes, `df /app/models` (tells whether a dashboard volume exists: if so it is now unused and can be detached — founder's call); boot log shows "[STARTUP] Embedding model loaded successfully" and no "No sentence-transformers model found". One paid live check (embedding path end to end): asked separately.

## 6. Rollback
One commit, no migration, no data: `git revert` / Railway "redeploy previous". The embedding cache in Redis is keyed by model name, which does not change.

## 7. Not in B3
- scikit-learn stays (required by sentence-transformers 2.3.1); B8 decides the ML stack.
- bleach → nh3 (#40) after B3. (2026-12-04: nh3 measured unfit; replaced by BeautifulSoup instead, see [the bleach design](2026-12-04_bleach_replacement_design.md).)
- The web app's npm packages get the same unused-package sweep after B3 (founder asked).

## 8. Review (independent, rev 1 → rev 2)
Verdict: approve with changes. Confirmed: the closure, the offline load path under a 40-hex revision, guarded optional imports of the removed packages, setuptools 84.2.1 safety.

| # | Finding | Applied |
|---|---------|---------|
| R1 | T1's top-level mapping cannot see OTel (namespace) | RECORD, full dotted path, longest prefix (§2.9) |
| R2 | Extras are leeches | `mcp[cli]`, `uvicorn[standard]` split; `EXTRAS` table enforced |
| R3 | I2 needs the env file or config refuses to import | `--env-file "$RUNNER_TEMP/api.env"` |
| R4 | Script import path; keep ml_models stdlib-only | `sys.path` insert in the script; T2 asserts no imports |
| R5 | #28 is moved, not fixed | §1, stated plainly |
| R6 | A Railway variable could override the image's model paths | names checked before the push (§5) |
| R7 | Audit should require setuptools too | `_DOCKER_REQUIRED = {torch, setuptools}` + tests |
| R8 | Forbid the ST fallback warning; no generic "Downloading" ban | in `image_boot.sh` FORBIDDEN |
| R9 | Xet cache doubles the layer | `rm -rf $HF_HOME/xet`, `du -sh` |
| R10 | I1: canonical names, explicit Dockerfile pins, reuse the freeze | `lock_matches_image.py` |
| R11 | Record container memory | `docker stats --no-stream` step |
| R12 | T4 as `sys.modules` is weak | source check instead (§3 T4) |

## 9. Build record (2026-12-03)
- **`42288f6`** — CI 3/3 green (CI 47145712307: 5,007 pass / 69 skip on Postgres 18; Images 47145712414; Audit 47145712337: trivy no longer reports setuptools, jaraco, wheel or protobuf).
- **Image run:** build log "Model baked: dimension 384" (88 MB in `/opt/tru8-models/st`, xet removed) then "Baked model loads offline: all-MiniLM-L6-v2 1110a243"; "lock 122 pins, image 124 packages (torch==2.5.1+cpu, setuptools==84.2.1 from the Dockerfile): exact match"; both boots free of every forbidden string incl. "No sentence-transformers model found"; image smoke 6/6; `--network none` "PASS embedding … offline=1".
- **Measured (baseline `25fe112` → `42288f6`):** image 791,982,401 → 755,498,562 bytes (−36.5 MB, while now carrying the 88 MB model: ~124 MB of packages left); container memory after boot 422.7 → 399.2 MiB (one `docker stats` sample each side: indicative). Railway build memory: not measured.
- **Mutation:** the guard, run against `main`'s requirements with `main`'s tracing.py counted, flags spaCy, the model, onnxruntime, tldextract and two OTel packages, and the `mcp[cli]` / `uvicorn[standard]` extras. The verifier's own harness confirmed each removed package, a namespace sibling and an unjustified extra are caught.
- **Independent verifier: PASS WITH NITS.** Fixed in the follow-up commit: lock check now fails closed on an editable (`-e`) freeze line and on a Dockerfile pinning torch/setuptools twice (+2 tests); download script docstring; C12 sentence on python-dotenv/PyYAML. Noted, no action: `uvicorn --reload` locally falls back to polling without watchfiles.
- Local suite: 4,975 pass; the 30 failures/errors are all Postgres/Redis connection refused (Docker down), as the 2026-12-02 baseline.

## 10. Live (2026-12-03, `6c240d0`)
- Before the push, read-only: Railway API service has 61 variables, none of HF_*/TRANSFORMERS*/SENTENCE*/TORCH*/OTEL/OTLP (names only read). `/app/models` was on the container overlay, not a volume (176 MB of re-downloaded models).
- Deployed ~160 s after the push. Health `6c240d0`. In the live container: `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `SENTENCE_TRANSFORMERS_HOME=/opt/tru8-models/st` (88 MB), no `/app/models`; `image_smoke embedding pdf_parse images html` 4/4 (embedding `@1110a243 offline=1`). Boot log: "[STARTUP] Embedding model loaded successfully", no download, no error.
- Memory (one sample each; the "before" process had been up longer): container `memory.current` 448.7 → 407.9 MiB; uvicorn RSS 547.3 → 520.4 MiB (~10 min after boot).
