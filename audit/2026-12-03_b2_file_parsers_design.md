# B2 — Untrusted-file parsers: design (rev 2, 2026-12-03)

**Rev 2 — independent review "approve with changes" (R1–R13), all taken:** R1 C8 corrected (soupsieve loads at boot) + soupsieve **4.1.4** (latest; 4.0.1/4.1.2 fix more deep-nesting slowdowns) · R2 C10 corrected (nltk loads with sentence-transformers) · R3 the upload extension list hoisted to a constant so T5 can import it; smoke imports `ACCEPTED_IMAGE_FORMATS` · R4 the `images` smoke uses the allowlist and adds MPO-opens / TIFF-refused inside the real image · R5 T7 **dropped**: the only PyPDF2 3.0.1 advisory (GHSA-4vvm, comment infinite loop) is unguarded only in content-stream parsing (`_data_structures.py:940`); the object reader our metadata path uses is already guarded (`:1061-1066`), confirmed by a local reproducer that returns the fallback at once · R6 + R7 prod verification automated and free: `railway ssh` runs `image_smoke pdf_parse images html` and a sync-engine `select 1` over Railway SSL · R8 T6 input carries `a < b`, `x<y` and a trailing `<` · R9 `audit.yml` is a gate; allowlist header updated; must land before the 2026-12-11 `review_by` · R10 T2 widened (animated GIF/WEBP, progressive JPEG); "SVG-as-PNG" dropped · R11 stale PyPDF2 uninstalled locally · R12 pypdf warnings counted in the parity run · R13 bleach is not an XSS boundary here (§6).

Plan: [security fix plan](2026-12-02_security_fix_plan.md) §B2. Process as B1b: design → independent review → `ci/b2-file-parsers` branch → tests → CI green (incl. the real image) → independent verifier → founder approval → fast-forward `main`.

## 0. Code facts (read 2026-12-03, `main` = `e176a58`)

| # | Fact | Where |
|---|------|-------|
| C1 | PyPDF2 is imported in ONE place: `_extract_pdf_metadata` (`PyPDF2.PdfReader(BytesIO)`, `reader.metadata or {}`, `.get("/Title"/"/Author"/"/CreationDate")`, `len(reader.pages)`). Any exception → fixed fallback dict. | `app/services/pdf_evidence.py:123-145` |
| C2 | That metadata feeds only a log line (`PDF metadata: <title>, <n> pages`) and the `total_pages` argument of `_search_pdf_for_claim`, which never reads it. The passage search, page numbers and evidence text all come from **pdfplumber/pdfminer.six**, which B2 does not touch. So the pypdf swap cannot change any evidence a check returns. | `pdf_evidence.py:92-106, 146-` |
| C3 | Both parses run in an executor under the module-wide `_PARSE_SEMAPHORE` (1) after the 20 MB cap. Unchanged. | `pdf_evidence.py:60-106` |
| C4 | Pillow is used by our code in ONE place: `ImageIngester.process` → `Image.open(io.BytesIO(image_bytes))` (lazy: header only, never `.load()`), then `.format` → MIME and `.size` → metadata. The bytes, not the decoded image, go to the vision model. Any exception → `success: False` with the error text. | `app/pipeline/ingest.py:424-476` |
| C5 | **The plan's "`checks.py:346`" Image.open citation is wrong.** The upload route never opens the file: it checks `content_type` starts `image/`, the extension is one of `.jpg .jpeg .png .gif .bmp .webp`, and the 6 MB size, then stores it. Only ingest (C4) parses it. | `app/api/v1/checks.py:396-413` |
| C6 | **MPO (pre-existing mislabel).** Pillow's JPEG opener returns an `MpoImageFile` (format `MPO`) for multi-picture JPEGs, which phone cameras write. `mime_map` has no `MPO`, so such a photo is sent to Gemini as `image/png`. The `formats=["JPEG", ...]` allowlist still admits it (the filter is on the opener's ID, `JPEG`; the opener then adopts MPO). | `PIL/JpegImagePlugin.py:844-848`; `ingest.py:427-436` |
| C7 | Third-party Pillow use: WeasyPrint (`Image.open`, `ImageOps.exif_transpose`) on the PDF export path; pdfplumber (`Image.new`, `ImageDraw.Draw`) and pypdfium2 (`Image.frombuffer`, `Image.merge`) only for page rendering, which we never call; sentence-transformers imports PIL. None of these APIs is removed in Pillow 11–13 (changelog survey below). | `.venv/Lib/site-packages` grep |
| C8 | **(corrected rev 2)** soupsieve is imported at `import bs4` (`bs4/element.py:12` → `bs4/css.py:4`), i.e. at every boot via `evidence.py:12` and `page_title.py:28`: a soupsieve that fails to import stops the app booting. Our code makes no `.select()`/`.select_one()` call (`page_title.py:173`, `evidence.py:741` parse only). bs4 4.12.3 passes `namespaces` as the tag's dict, which satisfies soupsieve ≥2.10's Mapping rule. | `bs4/css.py:59-66` |
| C9 | bleach: `ingest.sanitize_content` (`tags=[list]`, `strip=True`) and `evidence.py:650` (`tags=[]`, `strip=True`). | `ingest.py:48-67`, `evidence.py:650` |
| C10 | **(corrected rev 2)** nltk is not imported by our code, but `sentence_transformers/__init__.py:3` → `datasets/DenoisingAutoEncoderDataset.py:5` imports it at warmup and on every extract; gate = boot + the embedding smoke. psycopg2 serves the sync DB sessions (`database.py:29`). | |
| C11 | Python is 3.12 (Docker `python:3.12-slim`, local venv 3.12.5). Floors: Pillow 13 ≥3.11, soupsieve 4.0 ≥3.11.5, pypdf 7 / bleach 6.4 / psycopg2 2.9.13 / nltk ≥3.10. All met. New deps: none outside the lock (nltk 3.10.4 needs `defusedxml`, already pinned 0.7.1). | `Dockerfile:6`, PyPI JSON |
| C12 | Pins already in place from P0.3: `test_p0_pdf_metadata.py` (4 tests: metadata, defaults, garbage, page citation) and `test_p0_image_formats.py` (6 formats + malformed). `scripts/image_smoke.py` runs `pdf_parse`, `images`, `pdf_render` inside the real production image in CI. | |
| C13 | Lock rule: `constraints.txt` header says security bumps edit single pins surgically, never by refresh. `requirements.txt` has `PyPDF2>=3.0.0` (unpinned) and `Pillow==10.3.0`, `bleach==6.1.0`, `psycopg2-binary==2.9.9`. | `constraints.txt:20-23`, `requirements.txt:23,41,44,50` |
| C14 | Allowlist rows to delete when the pins move: `pillow 10.3.0`, `nltk 3.10.3`, `soupsieve 2.10`. PyPDF2 has only MODERATE/LOW rows (reported, never fail); it leaves the lock. | `.github/vuln-allowlist.yml:31-42, 96-106` |

### Baseline on real PDFs (current code, PyPDF2 3.0.1, measured locally 2026-12-03)
Probe: `_extract_pdf_metadata` + `_search_pdf_for_claim` on three public gov.uk PDFs, one process each (`scratchpad/b2_pdf_parity.py`; PDFs not committed).

| PDF | bytes | title / pages | matches (top-5 pages) | meta s / search s | peak MB |
|---|---|---|---|---|---|
| TCA treaty (TS 8/2021, the 2026-07-23 OOM file) | 7,805,181 | "Trade and Cooperation Agreement between UK and EU – CP 426" / 2555 | 23 (188, 6, 140, 142, 1) | 0.70 / 11.4 | 110 |
| The Khan Review | 6,340,855 | "The Khan Review - Threats To Social Cohesion…" / 150 | 136 (6, 8, 32, 37, 15) | 0.46 / 22.1 | 100 |
| TCA summary | 453,657 | "Untitled Document" (no /Title) / 34 | 14 (18, 3, 13, 11, 12) | 0.05 / 3.6 | 61 |

Metadata values come back as `TextStringObject` (a `str` subclass).

### Changelog survey (upstream notes, 2026-12-03)
- **Pillow 10.3 → 13.0:** removals are `PSFile`, `PyAccess`, `ImageMath.eval`, `ImageFile.raise_oserror`, BGR;15/16/24 modes, `Image._show`, `ImageCmsProfile.product_*`, `get_child_images` moved, and others we do not use. `Image.open(formats=)`, `.format`, `.size`, `Image.new`, `save` are unchanged. 12.2/13.0 close decompression-bomb bypasses (FITS, SPIDER, MPO/DCX/MIC seek, APNG, GIF).
- **pypdf 7.2:** `PdfReader(stream, strict=False, …)`; `reader.metadata` is `DocumentInformation | None`; `pages` is a Sequence (len works). Adds limits on decompressed size, xref entries, image size, recursion (raised as `PdfReadError` and similar), all of which our `except Exception` turns into the fallback.
- **soupsieve 4.0:** BREAK entries are about `template`/`iframe` content and stricter `:has()`; irrelevant without `.select()` (C8).
- **bleach 6.4.0:** no argument change; output changes only for invisible-character URI schemes and `formaction`. ⚠️ **bleach is unmaintained (repository archived 2026-06-10; 6.4.0 is the last release).** See §6.
- **nltk 3.10.4:** sandboxing and depth/time limits; we do not call nltk. **psycopg2 2.9.13:** bug fixes, no removals.

## 1. Correction to the plan
`checks.py:346` (C5) never opens the image: the allowlist goes on the one real parse (C4). Nothing else in the plan's B2 text is wrong.

## 2. Design
1. **Pins** (surgical, C13):
   - `requirements.txt`: `PyPDF2>=3.0.0` → `pypdf==7.2.0`; `Pillow==13.0.0`; `bleach==6.4.0`; `psycopg2-binary==2.9.13`.
   - `constraints.txt`: delete `PyPDF2==3.0.1`; add `pypdf==7.2.0`; `pillow==13.0.0`, `soupsieve==4.1.4`, `nltk==3.10.4`, `bleach==6.4.0`, `psycopg2-binary==2.9.13`; extend the header's SECURITY BUMPS line.
2. **`pdf_evidence._extract_pdf_metadata`:** `from pypdf import PdfReader`; otherwise unchanged (same keys, same defaults, same fallback). Comment lines that say "pypdf" already match.
3. **`ingest.py`:**
   - Module constant `ACCEPTED_IMAGE_FORMATS = ("JPEG", "PNG", "GIF", "BMP", "WEBP")`, the formats of the upload route's six extensions. The route's inline list becomes `checks.ACCEPTED_UPLOAD_EXTENSIONS` (same six, same message).
   - `Image.open(io.BytesIO(image_bytes), formats=ACCEPTED_IMAGE_FORMATS)`. Anything else (TIFF, PSD, ICO, EPS, …) fails exactly as a malformed file does today: `success: False`, "cannot identify image file", no model call.
   - `mime_map["MPO"] = "image/jpeg"` (C6).
4. **Allowlist:** delete the three rows (C14).
5. **`scripts/image_smoke.py`:** docstring PyPDF2 → pypdf; check names as optional CLI arguments (run a subset, for prod); `images` opens with `formats=ACCEPTED_IMAGE_FORMATS` (imported, not copied) and adds an MPO that must open as `MPO` and a TIFF that must be refused; new `html` check in the real image: `BeautifulSoup(...).select("div > p")` returns the expected node (soupsieve 4 loads under bs4 4.12.3), and `bleach.clean` on a fixed input equals the expected string (6.4 behaviour on our call shape).
6. No behaviour change anywhere else; no flag; no migration.

## 3. Tests
- **T1** (existing 4) `test_p0_pdf_metadata.py` passes unchanged on pypdf.
- **T2** (existing 7) `test_p0_image_formats.py` passes unchanged on Pillow 13; widened with animated GIF, animated WEBP and progressive JPEG.
- **T3 new:** a valid TIFF (and ICO) generated by Pillow, saved as `uploads/x.png` → `success: False`, "cannot identify image file", vision never called. Mutation: remove `formats=` and T3 goes red (the file opens).
- **T4 new:** an MPO written by Pillow (`save_all=True`, two frames, `format="MPO"`) as `uploads/x.jpg` → `success: True`, vision gets `image/jpeg`. Red on today's code (gets `image/png`).
- **T5 new:** `ACCEPTED_IMAGE_FORMATS` covers every entry of `checks.ACCEPTED_UPLOAD_EXTENSIONS` (ext → Pillow format via `Image.registered_extensions()`), so the two lists cannot drift.
- **T6 new:** `bleach.clean` on our two call shapes (ingest `sanitize_content`, evidence `tags=[]`) over a fixed input including `a < b`, `x<y` and a trailing `<` (6.2 changed those): script tags stripped, text kept. Exact output pinned on 6.1 first, so any 6.4 difference is seen and judged.
- ~~T7~~ dropped (R5).
- **Parity (manual, recorded here):** the baseline probe re-run on the new lock: metadata strings identical, match counts and top-5 pages identical, peak memory, time and `pypdf` warning count recorded (no material regression).
- **CI:** whole backend suite on Postgres 18; `images.yml` builds the real image and runs `image_smoke` (`pdf_parse`, `images`, `pdf_render`, new `html`); `audit.yml` (runs on `ci/**` because the allowlist changes) must pass with the three rows gone.

## 4. Prod verification (free)
Health on the new commit. Read-only, via `railway ssh` into the live container (founder approval asked with the deploy): `python -m scripts.image_smoke pdf_parse images html` (same result every run; a `PDF metadata:` log line alone cannot tell success from the fallback), and a sync-engine `select 1` (`app.core.database` sync engine over Railway SSL: the new psycopg2 wheel bundles a new libpq/OpenSSL and serves `email_notifications.py:99,155`, `push_notifications.py:187`). **One signed-in dashboard image upload by the founder covers B1b and B2 together** (upload route + Pillow 13 + OCR); it costs one check of the founder's own allowance and one vision call (~1p), so it is the founder's call.

## 5. Rollback
One commit, no migration, no data change: `git revert` or Railway "redeploy previous".

## 6. Not fixed here (new issues)
- **bleach is end-of-life** (not an XSS boundary here: the web renders no backend HTML — its only `dangerouslySetInnerHTML` is JSON-LD — and the PDF template is autoescaped, `checks.py:82`, only `font_face_css|safe`). 6.4.0 is the last release; no future security fixes. Replacement candidate: `nh3` (Rust ammonia bindings, maintained). Its tag handling differs (`strip` is its only mode; `tags` must be a set), so it is a behaviour change with its own pins → its own small step after B3. Issues log row. (2026-12-04: nh3 measured unfit; replaced by BeautifulSoup instead, see [the bleach design](2026-12-04_bleach_replacement_design.md).)
- **MPO mislabel** (C6) is fixed in this step; logged as found.
- pdfplumber/pdfminer.six are the heavy parser (C2) and have no open HIGH advisories; not touched.

## 8. Build record (2026-12-03)
- Branch `ci/b2-file-parsers`. Local venv synced to the new lock (`pip check` clean), stale PyPDF2 uninstalled (R11).
- Tests: T3 (TIFF/ICO/PCX/TGA refused), T4 (MPO → `image/jpeg`), T5, T6 (bleach output identical on 6.1.0 and 6.4.0), T2 widened (progressive JPEG, animated GIF/WEBP). Mutation runs: removing `formats=` turns T3 red (4/4); removing the `MPO` entry turns T4 red.
- Local smoke (`image_smoke pdf_parse images html pdf_render brotli`): 5/5 on the new lock.
- Full suite on the new lock: 4,954 passed; the 11 failed / 19 errors are the known Redis/Postgres connection-refused set (Docker down), identical to B1b.
- **Real-PDF parity (pypdf 7.2.0 vs PyPDF2 3.0.1):** metadata identical on all three PDFs; match counts and top-5 pages identical (23/136/14); metadata time 0.70→0.76 s, 0.46→0.50 s, 0.05→0.15 s; search time unchanged or faster; peak memory 110→114, 100→100, 61→66 MB; zero `pypdf`/`pdfminer` warnings.
- Independent build verifier: **pass** (59 tests; six mutation runs each turned the expected tests red; bleach 6.1.0 and 6.4.0 output byte-identical; OSV clean for all six target versions; lock and `pip check` clean). Nits fixed in the follow-up commit: the extension constant moved above the B1b comment it had split; the allowlist header no longer lists bleach as having advisories. Left alone: PyPDF2 prose in the historical `backend/docs/SOURCE_QUALITY_CONTROL_PLAN.md`.
- `ae4da72`: CI, Images (image smoke 6/6 in the real image, incl. embedding under Pillow 13 + torchvision) and Audit all green; also green on `9a2020e`.
- **Deployed 2026-12-03** (founder-approved): `main` → `f92dea3` (`ae4da72` + a register-only docs commit); Railway live in ~140 s. Prod: health on `f92dea3`; `railway ssh "python -m scripts.image_smoke pdf_parse images html"` → 3/3 (pypdf metadata + page-2 passage; JPEG,PNG,GIF,BMP,WEBP,MPO, TIFF refused; soupsieve 4.1.4, bleach 6.4.0); sync-engine `select 1` → 1 on psycopg2 2.9.13. **Correction to R6:** that connection is not SSL and never was. Prod runs `DATABASE_SSL` off, so the sync engine passes `sslmode=disable` (`database.py:11`) to `postgres.railway.internal`, Railway's private network (encrypted by Railway). B2 changed nothing there. Owed: one signed-in dashboard image upload (founder; covers B1b too).
