// @vitest-environment node
/**
 * No unused npm dependencies in the web app (founder rule 2026-12-03: "We
 * absolutely MUST NOT allow unused leeches"). The backend twin is
 * backend/tests/unit/test_requirements_used.py.
 *
 * Every `dependencies` entry must be imported or required by non-test source;
 * every `devDependencies` entry by any source, test, script or config file;
 * or either must be in INDIRECT with the reason it is needed without an
 * import. Before this guard, `sharp` shipped in the web image (with four
 * native libvips builds) and nothing used it: Next's image optimiser, its only
 * consumer, has been off since W1 (audit/2026-12-03_web_dead_weight_design.md).
 *
 * Known limits: an import inside a dead file still counts as use, as does a
 * string literal shaped like an import (e.g. a code sample on a docs page), and
 * a runtime dependency used only by `import type` passes although it belongs
 * in devDependencies. Comments are stripped before matching, so a package
 * named only in a comment does not count; but the stripper is a regex, so a
 * string holding `/*` and a later one holding `*\/` can swallow the code
 * between them. `require.resolve('pkg')`, `vi.mock('pkg')` and template-literal
 * `import(\`pkg\`)` are not recognised (nothing relies on them today).
 * Each INDIRECT reason that points at a file is anchored: the file must still
 * say it, so deleting the use turns this red.
 */
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join, relative } from 'node:path';
import { describe, expect, it } from 'vitest';

const WEB = join(__dirname, '..', '..');
const pkg = JSON.parse(readFileSync(join(WEB, 'package.json'), 'utf8')) as {
  dependencies: Record<string, string>;
  devDependencies: Record<string, string>;
};

// Needed without any import or require in our files. Each entry says why.
const INDIRECT: Record<string, string> = {
  'react-dom': 'a required peer of next; Next renders the app with it',
  '@tru8/shared':
    'our own workspace (no third-party code). Imports reach it through the @shared/* tsconfig path alias, not this link; kept as the declaration that web builds against shared',
  typescript: 'tsc (npm run typecheck) and next build type-checking',
  '@types/node': 'Node types for tsc',
  '@types/react': 'React types for tsc',
  '@types/react-dom': 'React DOM types for tsc',
  '@types/d3-force': 'types for d3-force (components/evidence-views/cartographer)',
  eslint: 'next lint',
  'eslint-config-next': '.eslintrc.json extends next/core-web-vitals',
  autoprefixer: 'postcss.config.js plugin key',
  postcss: "Next's CSS pipeline; a peer of autoprefixer; pins the hoisted postcss (W2 bumps it)",
  jsdom: 'the vitest environment (vitest.config.ts environment: "jsdom")',
};

// Where an INDIRECT reason points at one of our files, that file must still
// say it (a pattern), so removing the use leaves the package flagged.
const ANCHORS: Record<string, [string, RegExp]> = {
  jsdom: ['vitest.config.ts', /environment:\s*['"]jsdom['"]/],
  autoprefixer: ['postcss.config.js', /\bautoprefixer\s*:/],
  'eslint-config-next': ['.eslintrc.json', /"extends"\s*:\s*\[?\s*"next\//],
  '@tru8/shared': ['tsconfig.json', /"@shared\/\*"\s*:/],
  '@types/d3-force': ['components/evidence-views/cartographer/EvidenceMap.tsx', /from ['"]d3-force['"]/],
};

// shared/package.json is covered too: its devDependencies need a reason.
const SHARED = JSON.parse(readFileSync(join(WEB, '..', 'shared', 'package.json'), 'utf8')) as {
  dependencies?: Record<string, string>;
  devDependencies?: Record<string, string>;
};
const SHARED_INDIRECT: Record<string, string> = {
  typescript: "shared's own typecheck script (npm run typecheck -w shared)",
};

const SKIP_DIRS = new Set(['node_modules', '.next', 'public', 'design', 'coverage']);
const CODE = /\.(ts|tsx|js|jsx|mjs|cjs)$/;

function files(dir: string): string[] {
  const out: string[] = [];
  for (const name of readdirSync(dir)) {
    if (SKIP_DIRS.has(name) || name.startsWith('.')) continue;
    const p = join(dir, name);
    if (statSync(p).isDirectory()) out.push(...files(p));
    else if (CODE.test(name)) out.push(p);
  }
  return out;
}

const isTest = (p: string) =>
  /(^|[\\/])__tests__[\\/]|\.test\.[tj]sx?$/.test(p) || /^vitest\.(config|setup)\./.test(relative(WEB, p));

function stripComments(src: string): string {
  return src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/(^|[^:'"`])\/\/.*$/gm, '$1');
}

function imported(name: string, sources: string[]): boolean {
  const esc = name.replace(/[.*+?^${}()|[\]\\/]/g, '\\$&');
  const re = new RegExp(
    `(?:from\\s*|import\\s*\\(?\\s*|require\\s*\\(\\s*|import\\s+)['"]${esc}(?:/[^'"]*)?['"]`,
  );
  return sources.some((s) => re.test(s));
}

// This file names packages in string literals; it must not count as use.
const all = files(WEB).filter((p) => p !== __filename);
const read = (ps: string[]) => ps.map((p) => stripComments(readFileSync(p, 'utf8')));
const nonTestSources = read(all.filter((p) => !isTest(p)));
const allSources = read(all);

describe('every web dependency is used', () => {
  it('runtime dependencies are imported by non-test code', () => {
    const unused = Object.keys(pkg.dependencies).filter(
      (d) => !(d in INDIRECT) && !imported(d, nonTestSources),
    );
    expect(unused, 'web/package.json dependencies nothing imports: remove them, or add to INDIRECT with the reason').toEqual([]);
  });

  it('dev dependencies are referenced by a source, test, script or config file', () => {
    const unused = Object.keys(pkg.devDependencies).filter(
      (d) => !(d in INDIRECT) && !imported(d, allSources),
    );
    expect(unused, 'web/package.json devDependencies nothing uses').toEqual([]);
  });

  it('INDIRECT has no stale or imported entries', () => {
    const declared = { ...pkg.dependencies, ...pkg.devDependencies };
    expect(Object.keys(INDIRECT).filter((d) => !(d in declared)), 'INDIRECT lists packages no longer declared').toEqual([]);
    expect(
      // A runtime dependency is judged on non-test code, a dev one on everything.
      Object.keys(INDIRECT).filter((d) =>
        imported(d, d in pkg.dependencies ? nonTestSources : allSources),
      ),
      'INDIRECT lists packages our code imports directly',
    ).toEqual([]);
  });

  it('INDIRECT reasons still hold where they point at a file', () => {
    const broken = Object.entries(ANCHORS)
      .filter(([, [file, re]]) => !re.test(readFileSync(join(WEB, file), 'utf8')))
      .map(([name, [file]]) => `${name} (${file})`);
    expect(broken, 'INDIRECT reasons whose anchor is gone: remove the package or fix the reason').toEqual([]);
    const nextPeers = JSON.parse(
      readFileSync(join(WEB, '..', 'node_modules', 'next', 'package.json'), 'utf8'),
    ).peerDependencies as Record<string, string>;
    expect(nextPeers, 'react-dom is listed as needed by next').toHaveProperty('react-dom');
  });

  it('the root package.json declares no packages', () => {
    const root = JSON.parse(readFileSync(join(WEB, '..', 'package.json'), 'utf8'));
    expect([...Object.keys(root.dependencies ?? {}), ...Object.keys(root.devDependencies ?? {})]).toEqual([]);
  });

  it('shared/package.json declares nothing without a reason', () => {
    expect(Object.keys(SHARED.dependencies ?? {}), 'shared has no runtime dependencies').toEqual([]);
    const dev = Object.keys(SHARED.devDependencies ?? {});
    expect(dev.filter((d) => !(d in SHARED_INDIRECT)), 'shared devDependencies with no reason').toEqual([]);
    expect(Object.keys(SHARED_INDIRECT).filter((d) => !dev.includes(d)), 'stale SHARED_INDIRECT').toEqual([]);
  });

  it('matching ignores comments and needs a real import', () => {
    expect(imported('sharp', ["// import sharp from 'sharp'"].map(stripComments))).toBe(false);
    expect(imported('sharp', ["const s = require('sharp')"])).toBe(true);
    expect(imported('d3-force', ["import { forceSimulation } from 'd3-force';"])).toBe(true);
    expect(imported('@sentry/nextjs', ["import * as S from '@sentry/nextjs/client'"])).toBe(true);
    expect(imported('react', ["import x from 'react-dom'"])).toBe(false);
  });
});
