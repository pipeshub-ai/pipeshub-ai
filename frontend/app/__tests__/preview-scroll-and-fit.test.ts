import { describe, it, expect } from 'vitest';
import { readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';

// jsdom has no layout and drops `safe center`, so these rules are pinned in the source.
const app = path.join(__dirname, '..');
const read = (file: string) => readFileSync(path.join(app, file), 'utf8');

const previewDir = 'components/file-preview';
const previewFiles = (readdirSync(path.join(app, previewDir), { recursive: true }) as string[])
  .map((f) => f.replace(/\\/g, '/'))
  .filter((f) => f.endsWith('.tsx') && !f.includes('__tests__'));

describe('file preview scrolling', () => {
  it('keeps the scrollbar on every preview scroll area', () => {
    const uses = previewFiles.flatMap(
      (f) => read(`${previewDir}/${f}`).match(/file-preview-scroll-area[^"'`]*/g) ?? [],
    );
    expect(uses.length).toBeGreaterThan(0);
    for (const use of uses) expect(use).toContain('keep-scrollbar');
  });

  it('keeps the scrollbar on the boxes that scroll inside a preview', () => {
    const markdown = read(`${previewDir}/renderers/markdown-renderer.tsx`);
    expect(markdown.match(/className=(?:"|\{`)keep-scrollbar/g)).toHaveLength(3);
    expect(read(`${previewDir}/renderers/text-renderer.tsx`)).toMatch(/<SyntaxHighlighter[^>]*className="keep-scrollbar"/);
  });

  it('keeps the scrollbar on the record page preview pane', () => {
    expect(read('(main)/record/components/record-view-shell.tsx')).toContain('className="keep-scrollbar"');
  });
});

describe('image preview fit and zoom', () => {
  it('lets the record preview wrapper shrink and passes its zoom down', () => {
    const shell = read('(main)/record/components/record-view-shell.tsx');
    expect(shell).toMatch(/zoom: zoomLevel,\s*\['--preview-zoom' as string\]: zoomLevel,[^}]*minWidth: 0,/);
  });

  it('scales the image with the zoom and keeps an oversized one reachable', () => {
    const image = read(`${previewDir}/renderers/image-renderer.tsx`);
    expect(image).toContain("maxWidth: 'calc(100% * var(--preview-zoom, 1))'");
    expect(image).toContain("alignItems: 'safe center'");
    expect(image).toContain("justifyContent: 'safe center'");
  });
});
