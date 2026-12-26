import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

// Every font, stylesheet, script and image the interface loads ships with the build, so an install that cannot
// reach the internet looks the same as one that can. Hyperlinks (<a href>) are not loads and are not checked.

const ROOT = path.resolve(__dirname, '../..');
// Every top-level folder of the app's own code; tooling, tests and build output are not shipped as written.
const NOT_SHIPPED = new Set(['node_modules', 'tests', 'docs', 'scripts', 'electron', 'eslint-rules', 'types', 'coverage', 'out', '.next']);
const SOURCE_DIRS = readdirSync(ROOT, { withFileTypes: true })
  .filter((entry) => entry.isDirectory() && !entry.name.startsWith('.') && !NOT_SHIPPED.has(entry.name))
  .map((entry) => entry.name);
// The static export, when this checkout has built one.
const BUILD_DIR = 'out';
const SOURCE_FILE = /\.(?:css|scss|tsx?|jsx?|mjs|html)$/;
const BUILD_FILE = /\.(?:css|html)$/;
const SKIP = /(?:^|\/)(?:node_modules|__tests__|tests)(?:\/|$)|\.test\.[jt]sx?$/;

const ABSOLUTE = String.raw`(?:https?:)?\/\/`;
const LOADS = [
  new RegExp(String.raw`<(?:link|script|img|iframe|source|video|audio|embed)\b[^>]*?\b(?:href|src|srcSet)\s*=\s*\{?\s*["'\x60]${ABSOLUTE}[^"'\x60\s]*`, 'gi'),
  // Case-sensitive, so JavaScript's `new URL('https://…')` is not read as a CSS url().
  new RegExp(String.raw`(?<![\w$.])url\(\s*["']?${ABSOLUTE}[^"')\s]*`, 'g'),
  new RegExp(String.raw`@import\s+(?:url\()?\s*["']?${ABSOLUTE}[^"')\s;]*`, 'gi'),
];

function stripComments(text: string): string {
  return text.replace(/\/\*[\s\S]*?\*\//g, '').replace(/(^|\s)\/\/.*$/gm, '$1');
}

function externalAssetLoads(text: string): string[] {
  const code = stripComments(text);
  return LOADS.flatMap((pattern) => [...code.matchAll(pattern)].map((m) => m[0]));
}

function* files(dir: string, pattern: RegExp): Generator<string> {
  let entries: string[];
  try {
    entries = readdirSync(dir);
  } catch {
    return;
  }
  for (const entry of entries) {
    const full = path.join(dir, entry);
    const rel = path.relative(ROOT, full);
    if (SKIP.test(rel)) continue;
    if (statSync(full).isDirectory()) yield* files(full, pattern);
    else if (pattern.test(entry)) yield full;
  }
}

function offenders(dirs: string[], pattern: RegExp): string[] {
  const found: string[] = [];
  for (const dir of dirs) {
    for (const file of files(path.join(ROOT, dir), pattern)) {
      for (const load of externalAssetLoads(readFileSync(file, 'utf8'))) {
        found.push(`${path.relative(ROOT, file)}: ${load}`);
      }
    }
  }
  return found;
}

describe('self-hosted browser assets', () => {
  it.each([
    '<link href="https://fonts.googleapis.com/css2?family=Manrope" rel="stylesheet" />',
    '<link rel="preconnect" href="https://fonts.gstatic.com" crossOrigin="" />',
    '<script src="https://cdn.jsdelivr.net/npm/x.js"></script>',
    "<img alt='' src={'//unpkg.com/x.png'} />",
    "@import 'https://cdnjs.cloudflare.com/x.css';",
    '@font-face { src: url(https://fonts.gstatic.com/s/x.woff2); }',
  ])('refuses %s', (load) => {
    expect(externalAssetLoads(load)).not.toEqual([]);
  });

  it('ignores hyperlinks, comments and same-origin files', () => {
    expect(
      externalAssetLoads(
        [
          '<a href="https://docs.pipeshub.com/">Docs</a>',
          '/* <script src="https://example.com/embed.js"></script> */',
          "// see https://fonts.google.com/icons",
          "src: url('/fonts/manrope/manrope-latin-wght-normal.woff2') format('woff2');",
          "<svg xmlns='http://www.w3.org/2000/svg' />",
          "const base = new URL('https://record-link.invalid/');",
        ].join('\n'),
      ),
    ).toEqual([]);
  });

  it('the sources load no font, stylesheet, script or image from another host', () => {
    expect(offenders(SOURCE_DIRS, SOURCE_FILE)).toEqual([]);
  }, 60_000);

  it.skipIf(!existsSync(path.join(ROOT, BUILD_DIR)))('the built export loads none either', () => {
    expect(offenders([BUILD_DIR], BUILD_FILE)).toEqual([]);
  }, 60_000);
});
