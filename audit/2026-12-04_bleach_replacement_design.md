# Replace bleach with plain-text extraction: design (rev 3, 2026-12-04)

Issues log #40: bleach is end-of-life (6.4.0 is its last release; "no future releases including for security issues"). The plan said "replace with nh3". **Measured 2026-12-03, nh3 is unfit** (§0, C3). Founder decision 2026-12-03: replace bleach with BeautifulSoup (already a dependency), accepting changed text; any paid bench re-record or live check is priced and asked separately. Process as B3: design → independent review → `ci/bleach-to-text` branch → tests → CI green (real image) → independent verifier → founder approval → fast-forward `main`.

## 0. Code facts (read 2026-12-03/04, `main` = `fcbbb3f`)

| # | Fact | Where |
|---|------|-------|
| C1 | **Two call sites.** (a) `EvidenceExtractor._extract_main_content` — when trafilatura returns <100 chars, readability's summary HTML goes through `bleach.clean(content, tags=[], strip=True)` then `_sanitize_content` (mojibake fix + whitespace collapse). This is HTML → text. **Rev 2 (review #3): it has three callers** — evidence retrieval (`evidence.py:498`), the fact-check article fetch (`factcheck_api.py:197`; its `evidence_id = sha256(url + snippet)` changes on fallback pages, per check only) and the COMPARE tab's article reader (`article_reader.py:85`; stored `claim_comparison` rows keep their text). (b) `BaseIngester.sanitize_content` — every ingested user input: trafilatura text (URL, `:239`), readability summary HTML (URL fallback, `:277`), vision-OCR text (`:465`), YouTube transcript (`:705`); `bleach.clean` with a 16-tag allowlist, then whitespace collapse. Its output is the text claim extraction reads. | `app/services/evidence.py:650`, `app/pipeline/ingest.py:48-80` |
| C2 | **What bleach actually does to our text:** escapes `&`, `<`, `>` in text (`AT&T` → `AT&amp;T`, `5 > 3` → `5 &gt; 3`) — on PLAIN text inputs too, so the escapes reach the extraction prompt and, from there, claim text; keeps `<script>`/`<style>`/`<noscript>` CONTENT as text (`alert(1)`, `p{}`, "You need to enable JavaScript…"); glues words across block boundaries in some documents. Nothing downstream unescapes (`html.unescape` appears only in the YouTube adapter). Not an XSS boundary: the web renders backend text as text and the PDF template autoescapes (#40). | probe, `tests/unit/test_b2_parsers.py` T6 |
| C3 | **nh3 (0.3.8) measured on every recorded bench page** (scratchpad `bleach_cassette_probe.py`, the real `_extract_main_content` replayed over 180 HTML-200 cassette bodies): the bleach fallback ran on 4 pages. nh3 returned **empty text for a 149 KB SEC 6-K** (`TRU-82CF`, readability output has `<title>` inside `<body>`; html5ever discards the rest), and emitted literal `&nbsp;` on another. Unfit. | probe |
| C4 | **BeautifulSoup (`html.parser`) on the same 4 pages**, script/style/noscript/template removed, `get_text(" ")`: SEC 6-K 23,428 words vs bleach's 21,610 (bleach glued words) and its 131 escaped entities decoded; Express article identical to bleach; policymogul identical (empty both); policymogul (`TRU-C1A0-0001`; rev 3 correction — rev 1/2 named the TikTok page): bleach stored "You need to enable JavaScript to run this app." (46 chars) as evidence content, BeautifulSoup returns empty, so the item takes the existing JS-required / snippet-fallback path. TikTok (`A3E8`) is empty under both. | probe |
| C5 | **Bench inputs are all text submissions** (10/10 `input_type: text`), so `BaseIngester.sanitize_content` never runs in the bench. Site (a) does: its output feeds the score/distil/map request bodies, which are cassette keys. ~~Two claims' recorded requests will change: 82CF and A3E8.~~ **Wrong — see §12:** the probe filtered on `text/html` and missed a PDF served to the HTML path (issues log #47); the measured drift is 82CF and C1A0-0004. | probe |
| C6 | bleach's other users: `scripts/image_smoke.py` `html` check; `tests/unit/test_b2_parsers.py` T6 (pins bleach output). Dependencies: bleach requires only `webencodings`, which stays (cssselect2, html5lib, tinycss2 need it); `html5lib` stays (WeasyPrint). So exactly one lock entry leaves: `bleach`. | `pip show` |

## 1. Design
1. **New `app/utils/html_text.py`: `html_to_text(html: str) -> str`.** `BeautifulSoup(html, "html.parser")`; decompose `script`, `style`, `noscript`, `template`. **Rev 2 (review #1): block-aware, not `get_text(" ")`** — a separator at every tag split words and figures at inline markup (`3.<b>5</b>%` → `3. 5 %`, which the figure/date/temporal gates read). Now a space goes around every non-inline element and at `<br>` (unwrapped, since `html.parser` makes `<br/>` a container of the following text), none inside inline elements (a, b, em, span, sub, sup, font …); then `get_text("")`. Input contract in the docstring: readability/lxml-serialised HTML only, never raw page HTML (review #6, issues log #45). Entities decode (`&amp;` → `&`, `&nbsp;` → U+00A0, which the callers' `\s+` collapse turns into a space). `html.parser` (stdlib backend) on purpose: no lxml/html5lib dependency in this path, and it is what `page_title.py` already uses.
2. **Evidence fallback (a):** `bleach.clean(content, tags=[], strip=True)` → `html_to_text(content)`. Rest unchanged (the `_sanitize_content` call, the empty-result path).
3. **Ingest (b): the HTML input is parsed; plain-text inputs are not.** `sanitize_content(content, *, is_html: bool)` — **rev 2 (review #2): required keyword, no default**, so every caller states its input kind and a future HTML caller cannot fall into the plain-text path:
   - `is_html=True` (only the readability summary, `:277` → `:261` after the change): `html_to_text`.
   - plain text (trafilatura `:239`, OCR `:465`, transcript `:705`; after the change `:223`, `:449`, `:689`): **no HTML parsing at all** — running text through any HTML parser loses words that look like tags (`x<y`) and was the source of the `&amp;` escapes. Whitespace collapse only, as today.
   - The 16-tag allowlist goes: the extraction prompt now reads plain text, not text with `<p>`/`<li>` markup.
4. **`requirements.txt`:** remove `bleach`; **`constraints.txt`:** remove `bleach==6.4.0`; header line. `test_requirements_used.py` and CI `lock_matches_image.py` prove it.
5. **`scripts/image_smoke.py` `html` check:** `html_to_text` on a fixed document (script dropped, entity decoded, block words separated), plus soupsieve as today.
6. **Issues log #40** → fixed; plan line updated (nh3 unfit, measured).
7. **Rev 2 (review #4): bump `RETRIEVAL_CACHE_VERSION` to `2026-12-04`** — the per-claim evidence cache (24 h) would otherwise replay pools built with bleach text, including the TikTok banner as `content_basis="full"`. The bench does not read this cache. Other keys only miss once (`claim_extract` md5, `relevance:v2`, `embedding:`); `claim_text_hash` for URL-sourced claims loses `&amp;` and now matches the same claim submitted as text (a fix; consensus table has 0 rows).

## 2. Tests
- **T1 `html_to_text`:** script/style/noscript/template contents dropped; entities decoded; adjacent blocks not glued (`<p>link</p><div>Body</div>` → words separated); `<title>` inside body keeps the body text (the nh3 failure shape); empty input → `""`.
- **T2 evidence fallback:** `_extract_main_content` with trafilatura patched to return nothing and a readability-shaped summary: returns decoded text; a noscript-only summary returns empty (the JS-required path).
- **T3 ingest:** plain text keeps `AT&T`, `5 > 3`, `x<y` verbatim (no escapes); HTML summary → text without tags; every one of the four call sites passes the right `is_html` (source check, or call-level patch).
- **T4** the old T6 pins are retired (they pinned bleach); **rev 2:** the three `tests/unit/pipeline/test_ingest.py` tests that called `sanitize_content(html)` (`:268`, `:464`, `:628`) pass `is_html=True` and now also assert script CONTENT is dropped; `test_requirements_used`, `test_lock_matches_image`, full suite.
- **Probe re-run:** the cassette probe with the new code: the 4 fallback pages give the C4 results.
- **Bench (free replay):** expect cassette drift on exactly `TRU-82CF-2F81` and `TRU-A3E8-3199` and nothing else. **Paid re-record of those two claims: priced, then asked (founder rule).**
- **Live (paid, asked separately):** two URL submissions through the local pipeline route — one plain article (trafilatura path) and one with `&` in its text — to read the extracted claims for escapes and lost words.

## 3. Rollback
One commit; `git revert`. No data or migration. Stored evidence/claims keep whatever text they were saved with.

## 4. Not in this step
`page_title.py`'s own extraction is unchanged. No change to trafilatura settings.

## 8. Independent review (2026-12-04): APPROVE WITH CHANGES — all taken
1. `get_text(" ")` split words/figures at inline tags (`3.<b>5</b>%` → `3. 5 %`); on the SEC 6-K 228 of the "extra" words were inline splits → block-aware rewrite (§1.1), tests for `inter<em>national</em>`, `H<sub>2</sub>O`, `3.<b>5</b>%`.
2. Three existing ingest tests would fail under a plain-text default → `is_html` required, tests rewritten.
3. Two more callers of the fallback (fact-check, COMPARE) → C1.
4. Retrieval cache would replay bleach-era pools for 24 h → version bumped.
5. trafilatura 1.6.3 output is `txt` (no formatting); youtube-transcript-api 0.6.1 already unescapes and strips tags; OCR is model text → plain-text path correct.
6. `html.parser` is quadratic on unterminated `<` runs, but readability's lxml output removes the shape; the two EXISTING raw-HTML parses are exposed → issues log #45 (own step).
7. Bench: only 82CF and A3E8 change (confirmed). 8. Lock: exactly `bleach` leaves.

## 9. Build (2026-12-04, branch `ci/bleach-to-text`)
- `app/utils/html_text.py` (new) · `evidence.py` fallback · `ingest.py` `sanitize_content(…, *, is_html)` + four call sites · `config.py` cache version · `scripts/image_smoke.py` html check (`AT&T 3.5% next line`) · pins removed from `requirements.txt`, `constraints.txt`; allowlist note.
- Tests: `test_html_text.py` (10, 12 after §10), `test_text_ingest.py` (6, incl. an AST check of all four `is_html` values and the `TypeError` without it), three ingest tests rewritten, B2 T6 retired. With bleach and nh3 uninstalled from the venv: 52 pass across the touched + guard suites.
- **Probe re-run on the new code** (180 recorded HTML pages, 4 fallbacks): SEC 6-K 23,200 words, 0 escaped entities, 0.47 s (bleach: 21,610 words, 131 entities); Express identical to bleach (3,146 chars); TikTok banner and policymogul empty.

## 10. Independent verifier (2026-12-04): FAIL on one finding — fixed
1. **`html_to_text` was quadratic in sibling count** (bs4 `insert_before`/`insert_after`/`unwrap` each scan the parent's children): 4,000 paragraphs 1.86 s, a 2.3 MB page did not finish in 2 min, and `_extract_main_content` runs synchronously on the event loop. **Fix:** one iterative walk that reads the tree and never mutates it (explicit stack, so deep nesting cannot hit the recursion limit; string types exactly `get_text()`'s defaults). Measured: 4,000 paragraphs 0.06 s, 20,000 0.32 s, 100,000 (2.2 MB) 1.65 s. Output on the 4 bench fallback pages unchanged (SEC 6-K 149,810 chars / 23,200 words). New tests: 20,000 siblings + 5,000 `<br/>` under 5 s, 3,000-deep nesting, doctype/PI not text.
2. 33 adversarial text cases: no failures. Nit taken: `img` is inline (bleach parity, `foo<img>bar` stays `foobar`). Not taken: ruby/rt (rare; words are never lost, only spaced).
3–5. Callers complete, no `bleach` import left, lock: only `bleach` leaves; 52 tests + image smoke pass.
6–7. Doc nits fixed (counts, line refs, nh3 pointers in the B2/B3/web designs). **`RETRIEVAL_CACHE_VERSION` reads an env var of the same name: a Railway override would cancel the bump** — checked (names only) before deploy.

## 11. Re-verification of `b40aa6c` (2026-12-04): PASS WITH NITS — taken
Old vs new identical on 43 adversarial inputs (only the intended `img` change) and on all 180 bench HTML bodies through readability (0 differences; 8.22 s → 4.66 s total). Linear: walk time ≈ parse time (100k paragraphs 1.70 s vs 1.63 s parse); no RecursionError at 20,000 levels. String types match `get_text()` exactly. Nits taken: `ruby rb rp rt rtc` inline (a CJK word no longer splits around a ruby annotation; reading text still not yielded), new test; nesting test raised to 20,000 levels.

## 12. Bench (free replay, 2026-12-04) — measured against a control arm
`--all` on the branch, a quiet re-run, a **control arm on `main` (`fcbbb3f`)** and a per-claim A/B with an EMPTY Redis database each run (`REDIS_URL=…/7`, flushed between runs):

| Claim | `main` | branch | Cause |
|---|---|---|---|
| TRU-82CF-2F81 | drift 18 | drift 17–18 | pre-existing (drifts on `main`; known non-converging) — the SEC text also changes here |
| TRU-B4A3-C42D | drift 2 (full run) / **19 (clean A/B)** | drift 18–19 | pre-existing: identical on `main` with an empty cache |
| TRU-93DD-F4B7 | clean | drift 16 once, clean on the quiet re-run | machine load (a verifier was timing parses alongside) |
| **TRU-C1A0-0004** | **clean** | **drift 20, every run** | **this change.** The one differing request is relevance scoring; the only diff is `&lt;`/`&gt;` → `<`/`>` inside a **binary PDF body** (hklaw.com `…summary.pdf?la=fr`, `application/pdf`) that `_extract_page_content` sent down the HTML path because it detects PDFs by URL suffix only (`evidence.py:426`) — issues log #47, pre-existing |

Control arm totals: 135 ok / 15 warn / 16 fail / 2 unexercised (the S7 baseline exactly). Branch quiet run: 117 / 13 / 17 / 2 — the difference is C1A0-0004's 19 observations going unread behind its drift fail. A3E8 and C1A0-0001 do not drift (the banner was under the evidence minimum). A probe over EVERY recorded GET-200 body (not only `text/html`) finds evidence text differs on exactly 2 pages (SEC 82CF, policymogul 0001).

With Docker up: integration + performance 83 pass; 1 fail, `test_cache_monitoring::test_cache_miss_increments_counter`, which reads a real Redis key an earlier test in the same file caches (passes on a fresh Redis, fails on the second run; cache code and test untouched by this branch) — issues log #48.

## 13. Live (2026-12-04, `main` = `a7dddfa`)
Founder approved the deploy with #47 next and one re-record of C1A0-0004 after it. Before: Railway variable NAMES checked — no `RETRIEVAL_CACHE_VERSION` override (61 names). After: health `healthy`/`production` on `a7dddfa` (~140 s); in the live container (`railway ssh`, read-only) `image_smoke html pdf_parse` 2/2, `import bleach` → ModuleNotFoundError, `html_to_text("<p>AT&amp;T 3.<b>5</b>%<script>x</script></p><p>next</p>")` → `AT&T 3.5% next`, `RETRIEVAL_CACHE_VERSION` = `2026-12-04`.
