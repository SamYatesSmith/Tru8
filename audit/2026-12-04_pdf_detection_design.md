# PDFs reaching the HTML path (issues log #47): design (rev 2, 2026-12-04)

Founder approved 2026-12-04 ("Deploy, then fix #47"): fix, then ONE paid re-record of the affected bench claims, priced and asked first. Process: design → independent review → branch `ci/pdf-detection` → tests → CI (real image) → verifier → founder approval → fast-forward `main`.

## 0. Facts (code + cassettes, `main` = `9158c7d`)
| # | Fact | Where |
|---|------|-------|
| F1 | `_extract_from_page` routes to the PDF extractor only when `url.lower().endswith(".pdf")`. Everything else is fetched with `client.get` (whole body, no size cap) and its `response.text` handed to trafilatura/readability. The response content-type is never read. | `evidence.py:418-500` |
| F2 | **3 of the 14 PDFs in the bench recordings take the HTML path:** `hklaw.com/…summary.pdf?la=fr` (C1A0-0004 — suffix hidden by a query), `bankofengland.co.uk/…/working-paper/2024/fire-sales-of-safe-assets` (B4A3) and `osti.gov/pages/servlets/purl/1768585` (93DD) — the last two have no `.pdf` anywhere; all three are served `application/pdf`. A suffix fix alone catches 1 of 3. | cassette scan (GET-200 content types: html 180, json 74, pdf 14, xml 1) |
| F3 | What that does: the PDF's bytes, decoded as text, become "evidence". On C1A0-0004 the binary reaches the relevance prompt (bleach design §12). A Bank of England working paper — a primary source — is lost as garbage instead of read. | bleach design §12 |
| F4 | The PDF extractor streams the download with a 20 MB cap (content-length precheck + mid-stream) and serialises pypdf parses module-wide (`_PARSE_SEMAPHORE`, the 2026-07-23 OOM guard). Download and parse are one method, `extract_evidence_from_pdf(url, claim, max_results)`. | `pdf_evidence.py:29-120` |
| F5 | Other fetchers: `article_reader.fetch_article_text` (COMPARE) already refuses any non-`html` content-type, so a hidden PDF there is merely downloaded then refused; its suffix check has the same query blind spot. `factcheck_api._extract_factcheck_text` has no content-type check (fact-check article pages; a PDF there is unlikely). | `article_reader.py:66-80`, `factcheck_api.py:188-200` |

## 1. Design
1. **`app/utils/url_utils.py`: `is_pdf_url(url) -> bool`** — the URL's PATH ends in `.pdf`, case-insensitive; query and fragment ignored. Replaces the two `endswith(".pdf")` checks (`evidence.py`, `article_reader.py`).
2. *(Superseded by §5 item 10: built as a separate `extract_from_bytes` method, not a kwarg.)* **`pdf_evidence.extract_evidence_from_pdf(url, claim, max_results, *, pdf_bytes: bytes | None = None)`** — when `pdf_bytes` is given, no download: the same 20 MB cap is applied to the bytes, then the same serialised parse. One parse path, one set of guards.
3. **`_extract_from_page`:** the existing PDF branch becomes `self._pdf_evidence(search_result, claim, pdf_bytes=None)` (body unchanged). After the HTML-path fetch, **before** any HTML extraction: if the response is a PDF — content-type `application/pdf` / `application/x-pdf`, or the body starts with `%PDF-` (servers that send `application/octet-stream`; *superseded by §5 item 1 and §7: `%PDF-` within the first 1 KB, sniffed only when the content type is not `text/*`*) — return `self._pdf_evidence(search_result, claim, pdf_bytes=response.content)`. No second request (the bytes are in hand; no new cassette key). Logged `[PDF ROUTE] content-type …` so the route is visible.
4. **`factcheck_api._extract_factcheck_text`:** skip a response whose content-type is a PDF (returns `None`, the existing "no text" path). One line; same fault shape.
5. **`RETRIEVAL_CACHE_VERSION` → `2026-12-04b`** (what retrieval gathers changes for these sources).

## 2. Tests
- `is_pdf_url`: `.pdf`, `.PDF`, `.pdf?la=fr`, `.pdf#page=2` true; `/report`, `/pdf/viewer`, `?file=a.pdf`, `.pdfx` false.
- `_extract_from_page` with a mocked client: (a) `application/pdf` response at a suffix-less URL → PDF extractor called with `pdf_bytes`, snippet `content_basis="pdf"`, trafilatura NOT called; (b) `application/octet-stream` + `%PDF-` body → same; (c) `text/html` → HTML path unchanged; (d) a `.pdf?la=fr` URL → the pre-fetch PDF branch (download inside the extractor).
- `extract_evidence_from_pdf(pdf_bytes=…)`: no HTTP call; over-cap bytes → `[]`; a real small PDF (the B2 fixture) → matches with page numbers.
- factcheck: PDF content-type → `None`.
- **Probe:** replay the three cassette PDFs through `_extract_from_page` offline → each now yields a `pdf` snippet (page-numbered text, not binary).
- **Bench (free):** expected drift on exactly 93DD, B4A3, C1A0-0004 (their PDFs now produce real text). Compared against a `main` control per claim on an empty Redis DB (method from the bleach design §12). **Paid re-record of those three: priced, then asked.**

## 3. Not in this step
- The HTML-path fetch has no byte cap (`client.get` reads the whole body). A hidden PDF now gets the 20 MB cap before PARSING, but its download is still uncapped, as every HTML page is today. A streamed, capped page fetch is its own step (it touches every fetch).
- Other binary types (images, octet-stream without `%PDF`) on the HTML path: none in the recordings; not addressed.
- Issues log #45 (`html.parser` on raw HTML) is separate.

## 4. Rollback
One commit; `git revert`. No data or migration.

## 5. Independent review (2026-12-04): APPROVE WITH CHANGES — all taken
1. Route after `raise_for_status`, before any `response.text`; content type parsed as `split(";")[0].strip().lower()` (corpus has `application/pdf;charset=utf-8`); magic `%PDF-` anywhere in the first 1 KB (spec allows leading bytes); record `ACCESSIBLE` on the route (a hidden PDF could log `JS_REQUIRED`).
2. **Pre-existing, folded in:** the PDF download client had no `follow_redirects`; httpx defaults to False and `raise_for_status` raises on a 3xx, so every redirecting `.pdf` URL returned `[]` silently. Bench-neutral (0 recorded 3xx).
3. Memory: same cap + semaphore; cap checked BEFORE queueing; the HTML client now closes before the parse wait.
4. Latency: routed PDFs add parse time to the one serialised queue (offline: BoE 8.2 s / 84 pages, hklaw 4.9 s, osti 0.8 s) behind the 30 s fetch-phase deadline → log semaphore waits ≥ 1 s; B4A3 control arm run twice.
5. Snippet fields match the existing branch; nothing downstream keys on a `.pdf` URL.
6. No new cassette key (signatures are method + URL + query + body hash); drift expected on exactly 93DD, B4A3, C1A0-0004.
7. One shared `is_pdf_response` in evidence + factcheck. 8. **Logged, not built:** a `.pdf` URL that gets 403 is dropped with no snippet fallback (HTML 403s get one) — issues log #49. 9. Tests added (below). 10. Extractor split into download + `extract_from_bytes` rather than a kwarg.

## 6. Build (branch `ci/pdf-detection`)
- `url_utils.is_pdf_url`; `pdf_evidence.is_pdf_response`; `PDFEvidenceExtractor.extract_evidence_from_pdf` (download, now `follow_redirects=True`) → `extract_from_bytes` (cap before queue, semaphore wait logged); `evidence._pdf_evidence` helper; `_extract_from_page` closes the client after the fetch, routes PDF responses with the bytes in hand (`[PDF ROUTE]` log); `factcheck_api` skips PDF responses; `article_reader` uses `is_pdf_url`; `RETRIEVAL_CACHE_VERSION` `2026-12-04b`.
- Tests: `test_is_pdf_url.py` (12), `services/test_pdf_route.py` (15: content types incl. parameters/case/x-pdf, octet-stream + leading bytes, `.text` never read on a PDF, suffix-less PDF routed with the bytes and no second request, `.pdf?la=fr` takes the download branch, HTML path unchanged, no-match → `None`, over-cap bytes never parsed, bytes + download share the parse semaphore, download follows redirects, fact-check skips a PDF); existing PDF guard + header tests pass (36 total).
- **Cassette probe** (real `_extract_from_page` under `HttpxCassette` replay, scratchpad `pdf_route_probe.py`): osti → `pdf` p.2, BoE → `pdf` p.3, hklaw → `pdf` p.1; **0 misses, 1 hit each** (no new request).
- Observed, pre-existing, logged as #50: the PDF text extractor glues words on some PDFs (BoE: "FromSeptembertoOctober2022"). Affects every `.pdf` URL today; its own step.

## 7. Verifier (2026-12-04): PASS WITH NITS — all taken
Dedent proven mechanical (difflib on the old block minus 4 spaces: only the `client.get` line and the route block differ); exception handling equivalent; cap before the semaphore; tests prove their names (would fail on a re-download, without `follow_redirects`, or without the shared semaphore). Nits taken: (1) bytes are sniffed for `%PDF-` only when the content type is not `text/*` — an HTML page titled "Export as %PDF-1.7" stays HTML (test added); (2) a no-mock test: the P0.3 hand-written 3-page PDF through `extract_from_bytes` cites page 2; (3) superseded lines in §1 marked; (4) `get_running_loop()`. Noted, no action: the HTML-path download stays uncapped (§3).

## 8. Bench (free replay, A/B on an empty Redis DB per run, `main` = `9158c7d`)
| Claim | `main` | branch |
|---|---|---|
| 93DD | drift 16 / 69 hits | drift 16 / 69 |
| B4A3 (×2) | drift 13 / 48, then 19 / 52 | drift 13 / 48, then 13 / 47 |
| C1A0-0004 | drift 20 / 39 (bleach) | drift 21 / 37 |

**All three already drift on `main`, with near-identical counts, so the free bench cannot see this change** (93DD is timing-dependent: clean on an earlier `main` control, 16 misses now; B4A3 varies run to run on unchanged code, as CLAUDE.md records). The evidence for the fix is the per-page cassette probe (§6: three `pdf` snippets, 0 misses). Making these three claims measurable again needs the paid re-record (founder approved in principle; priced and asked before it runs).

## 9. Live (2026-12-04, `main` = `58060ec`)
Founder approved. Health `healthy`/`production` on `58060ec` (~80 s). In the live container (`railway ssh`, read-only, no network): an `application/octet-stream` PDF and an `application/pdf;charset=utf-8` response route as PDF; an HTML page titled `%PDF-1.7` stays HTML; `is_pdf_url` true for `.pdf?la=fr`, false suffix-less; `extract_from_bytes` on the image-smoke PDF cites page 2; `RETRIEVAL_CACHE_VERSION` = `2026-12-04b`; `image_smoke pdf_parse html` 2/2. Owed: the paid re-record of 93DD, B4A3, C1A0-0004 (asked separately).
