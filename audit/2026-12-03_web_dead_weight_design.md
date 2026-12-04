# Web dead weight — the npm sweep: design (rev 2, 2026-12-03)

**Rev 2** applies the independent review (approve with changes, §8) and records what was built.

Founder rule 2026-12-03: "We absolutely MUST NOT allow unused leeches." B3 applied it to the backend ([B3 design](2026-12-03_b3_dead_weight_design.md)); this applies it to the web app. Process as B3: design → independent review → `ci/web-dead-weight` branch → tests → CI green (real web image) → independent verifier → founder approval → fast-forward `main`.

## 0. Sweep (read 2026-12-03, `main` = `dcad2ea`)

Workspaces: root `package.json` (no dependencies; workspaces `shared`, `web`), `shared/package.json` (devDependency `typescript` only), `web/package.json` (13 dependencies, 16 devDependencies). One root `package-lock.json`.

| Package | Used by | Verdict |
|---|---|---|
| `@clerk/nextjs` | 33 files (auth, middleware) | used |
| `@sentry/nextjs` | `instrumentation.ts`, `next.config.js`, `sentry.client.config.ts`, `app/global-error.tsx` | used |
| `@tru8/shared` | our own workspace; code imports it through the `@shared/*` path alias (`tsconfig.json:22-24`, 10+ lib files) | used (no third-party code) |
| `@vercel/og` | the three `app/api/og/*` routes | used |
| `clsx`, `tailwind-merge` | `lib/utils.ts` `cn()`, used by 4 files | used |
| `d3-force` | `EvidenceMap.tsx` (rendered by `CartographerView`) | used |
| `lucide-react` | 41 files | used |
| `next`, `react`, `react-dom` | the app | used |
| `posthog-js` | `lib/analytics.ts`, used by 28 files | used |
| **`sharp`** | **nothing.** No import anywhere in web/, shared/ or scripts. Its only consumer was Next's image optimiser (`/_next/image`), switched OFF by W1 (`next.config.js:23` `images.unoptimized: true`; CI guards `/_next/image -> 404`, `images.yml:347-350`). `@vercel/og` renders with satori + resvg-wasm, not sharp. `npm explain sharp`: required only by `tru8-web`; `next@14.2.35` lists no sharp dependency. | **unused — remove** |
| devDependencies | `@testing-library/*` + `jsdom` + `@vitejs/plugin-react` + `vitest` (vitest config/setup, 22 test files); `playwright` (`scripts/verify-page.mjs`); `eslint` + `eslint-config-next` (`next lint`, `.eslintrc.json` → `next/core-web-vitals`); `tailwindcss` + `autoprefixer` + `postcss` (`postcss.config.js`); `typescript` + `@types/{node,react,react-dom,d3-force}` (tsc, next build) | used |

**Why sharp was there:** `c2caab4` (2026-10-12) added it to silence Next's "'sharp' is required … in standalone mode" warning. That warning comes only from `optimizeImage` (`image-optimizer.js:665-667`), which `images.unoptimized` (W1, 2026-12-02) now stops before it runs.

**sharp is shipped:** the web image's standalone output carries `node_modules/sharp` plus four native builds (`@img/sharp-linux-x64`, `sharp-linuxmusl-x64`, `sharp-libvips-linux-x64`, `sharp-libvips-linuxmusl-x64`) — Images run 47147364059, step "sharp in the standalone output". That is libvips/librsvg/libheif in production, unreachable today only because W1 holds.

**Lock:** `npm ls --all` reports five `extraneous` entries (`@emnapi/core`, `@emnapi/runtime`, `@emnapi/wasi-threads`, `@napi-rs/wasm-runtime`, `@tybys/wasm-util`). They are NOT orphans: each is an optional wasm32-wasi fallback required by `@img/sharp-wasm32`, `@rolldown/binding-wasm32-wasi` (vitest) or `@unrs/resolver-binding-wasm32-wasi` (eslint), marked `optional` in the lock, and npm calls them extraneous only because this platform does not need them. `@emnapi/runtime`'s production path is via sharp and leaves with it; its dev paths stay.

## 1. Corrections to the plan
- **W2 bumps sharp to ^0.35.6 "as defence in depth behind W1"** (plan §W2) and verifies "musl sharp binary loads". Removing it is strictly better: no libvips in the image at all. W2's sharp bullet and its verify line are replaced by this step; the allowlist's `sharp 0.33.5` row (phase W2) retires.
- **W3 caution (recorded, not acted on):** from Next 15, `next` itself lists `sharp` as an optional dependency, so W3 (Next 16) would bring it back silently. W3 must decide then: keep `images.unoptimized` and stop it installing (`npm install --omit=optional` is too broad; an `overrides` entry or a post-install check), or accept it. The guard below does not see transitive packages, so the web image step (§2.4) is what will notice.

## 2. Design (as built)
1. **`web/package.json`:** remove `sharp` (`npm uninstall sharp --workspace=web`; npm 10.9.9 did NOT hit the "edgesOut" crash the plan warns of). **Lock diff, verified exactly as the review predicted:** 25 entries removed — `sharp`, `sharp/node_modules/semver`, 19 `@img/*`, `color`, `color-string`, `simple-swizzle`, `is-arrayish` (sharp's chain was their only consumer); 3 flags flip to `"dev": true` because every remaining consumer is a devDependency — `detect-libc` (lightningcss), `color-convert` (chalk, wrap-ansi-cjs), `@emnapi/runtime` (optional wasm fallbacks); the `web` entry loses `sharp`. Nothing added, no version moved.
2. **`next.config.js`:** the W1 comment says sharp is gone, so re-enabling the optimiser needs it re-added.
3. **Anti-leech guard (web), `web/lib/__tests__/dependencies-used.test.ts`** (vitest; `ci.yml:120-121` runs `npx vitest run` in web/):
   - every `dependencies` entry imported or required (`'pkg'` or `'pkg/…'`, comments stripped) by non-test code; every `devDependencies` entry by any source, test, script or config file (`vitest.config.ts`, `vitest.setup.ts`, `scripts/`, `tailwind.config.ts` …); the guard file excludes itself (it names packages in strings);
   - or listed in `INDIRECT` with its reason: `react-dom` (a required peer of next), `@tru8/shared` (our own workspace, no third-party code; imports reach it through the `@shared/*` tsconfig alias, not this link — kept as the declaration that web builds against shared; the review called removing it the founder's choice), `typescript`, the four `@types/*`, `eslint`, `eslint-config-next`, `autoprefixer`, `postcss`, `jsdom` (vitest's environment string). `tailwindcss` is NOT indirect: `tailwind.config.ts` imports it;
   - `INDIRECT` entries must still be declared and must not be imported (a runtime entry judged on non-test code, a dev entry on everything);
   - **`shared/package.json` covered:** no runtime dependencies; `typescript` (devDependency) listed with its reason (shared's own `typecheck` script).
   - **Known limits (in the file):** an import in a dead file counts; so does a string literal shaped like an import; a runtime dependency used only by `import type` passes although it belongs in devDependencies.
4. **`images.yml` web job — the informational step became a guard:** no `node_modules/sharp`, no `@img/sharp-*`, no `libvips*.so*` anywhere under `/app` (no `-maxdepth`: at W3 sharp could nest under `next/node_modules`); a positive control must find `node_modules/next`, and a failed `docker run`/`find` fails the step instead of reading as "none". `if: always()` dropped.
5. **Allowlist:** `sharp 0.33.5` row deleted; header notes it.
6. **Docs:** plan §W2 sharp bullet and its verify clause struck through to a pointer here; plan line 47 (P0 web image `require('sharp')`) and `2026-12-02_p0_safety_net_design.md:74` ("informational") updated.
7. **W3 note (review finding 8):** next@15.5.29 lists `sharp: "^0.34.3 || ^0.35.5"` and next@16.5.0 `sharp: ^0.35.6` as optionalDependencies. npm `overrides` cannot delete a dependency and `--omit=optional` would also drop `@next/swc-*`; the realistic W3 options are accept sharp, or prune `node_modules/sharp` + `@img` from the standalone output in the Dockerfile — with the §2.4 guard as the proof either way.

## 3. Tests
- **T1** guard: 5 tests pass on the new tree. **Before the removal** it failed naming exactly `sharp`. **Mutation (final guard):** `sharp` restored + an unreferenced devDependency `left-pad` added → fails naming both; restored.
- **T2** web suite 39 files / 252 tests pass; `npm run typecheck` clean; eslint clean on the new file. `next build` runs in CI and in the image job.
- **I1** images.yml web: `/_next/image -> 404`, OG card renders (proves `@vercel/og` never needed sharp; its deps are `@resvg/resvg-wasm` + `satori`), the new no-sharp/libvips guard.

## 4. Measurements
The web job prints no size today. A baseline commit on the branch adds `WEB IMAGE SIZE` (touching `images.yml` builds both images), so "before" is today's web image; "after" is the removal commit.

## 5. Prod verification (free)
Web health (`GET /` 200), `/_next/image` 404, `/api/og/default` PNG, a signed-out `/dashboard` redirect — the same four as CI, against `https://www.trueight.com` after Railway deploys the web service.

## 6. Rollback
One commit, no data: `git revert`.

## 7. Not in this step
W2's other bumps (Sentry, postcss, Node 22, `npm audit fix`), bleach → nh3 (#40). (2026-12-04: nh3 measured unfit; replaced by BeautifulSoup instead, see [the bleach design](2026-12-04_bleach_replacement_design.md).)

## 8. Review (independent, rev 1 → rev 2)
Verdict: approve with changes. Confirmed: sharp unused at build and runtime (Next's `require(NEXT_SHARP_PATH||"sharp")` is in a try/catch, `image-optimizer.js:155-165`; the standalone "sharp is required" error is only inside `optimizeImage`, behind `unoptimized`; no opengraph-image/icon files or static image imports, so no build-time blur); the 5 "extraneous" lock entries are genuine optional wasm fallbacks; CI runs the guard.

| # | Finding | Applied |
|---|---------|---------|
| 1 | sharp unused, build + runtime | confirmed, no change |
| 2 | §2.3 as written fails today (react-dom, jsdom, tailwindcss, self-scan) | built as §2.3 rev 2 |
| 3 | `@tru8/shared` passes for the wrong reason (alias) | INDIRECT with the honest reason; no alias matching |
| 4 | sweep missed `shared/package.json` | guard covers it |
| 5 | "any other change is a stop" would trip on expected changes | exact expected diff in §2.1; matched |
| 6 | npm 10.9.9 crash risk untested | ran: no crash |
| 7 | image guard could miss nested sharp / pass on a failed search | no maxdepth, libvips files, positive control, fail on error |
| 8 | W3: next ≥15 brings sharp as optional | note in §2.7 |
| 9 | two more doc lines mention sharp | updated |
| 10 | CI runs the guard | confirmed |
| 11 | known limits | in the test header and §2.3 |

## 9. Build record (2026-12-03)
- **`d76b795`** — CI 3/3 green (CI 47156353036: web suite incl. `dependencies-used.test.ts`; Images 47156353001; Audit 47156352713). Web image: `/`, `/_next/image` 404, icon, signed-out `/dashboard` redirect, OG card PNG all PASS; container log only the Next banner and "Ready" (no sharp warning); "PASS: no sharp or libvips in the image (control found next)" — the baseline run (47154871140) listed `/app/node_modules/sharp` and four `@img/sharp-*` dirs.
- **Web image size:** 88,214,725 → 73,159,128 bytes (84 → 69 MB, −17%).
- **Independent verifier: PASS WITH NITS.** Lock diff exactly §2.1 (script-checked); matcher handles side-effect, `export … from`, `export *`, dynamic and multi-line imports; mutation with `sharp` + `left-pad` flags exactly those. Fixed in the follow-up commit: INDIRECT reasons that point at a file are now anchored (the file must still say it; react-dom checked against next's peerDependencies); `postcss` reason corrected (a peer of autoprefixer only); stripper and unrecognised-form limits documented; the image search runs as root; root `package.json` asserted empty; `images.yml` header no longer lists libvips; why sharp was added (`c2caab4`) recorded and the 2026-10-12 register line pointed here.
- **Open, outward-facing (founder):** Dependabot PRs #23 (sharp → 0.35.5) and #2 (a group bump including sharp → 0.35.6) target the removed package — close #23 after merge; #2 rebases. Merged as-is, either would turn the guard red.

## 10. Live (2026-12-03, `479999e`)
Railway web deployment SUCCESS ~180 s after the push. Against `https://www.trueight.com`: `GET /` 200; `/_next/image?url=/icon-192.png` 404; `/api/og/default` 200 `image/png` 14,431 bytes (PNG magic); signed-out `/dashboard` 307 → `/?auth_redirect=true&redirect_url=%2Fdashboard`. The live container itself was **not** searched (an ssh into the web service was outside the founder's approval and was refused); the no-sharp/libvips evidence is the CI guard on the same commit (Images 47158571233).
