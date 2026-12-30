import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MarkdownRenderer } from '../markdown-renderer';

vi.mock('@/app/components/theme-provider', () => ({ useThemeAppearance: () => ({ appearance: 'dark' }) }));

describe('the width of a Markdown preview', () => {
  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response('Some text\n\n| Area | Notes |\n| --- | --- |\n| Search | A long note |\n')),
    );
  });
  afterEach(() => vi.unstubAllGlobals());

  it('lets a table widen the page to the whole preview, and keeps text at a readable width', async () => {
    render(<MarkdownRenderer fileUrl="blob:doc" fileName="doc.md" />);
    const text = await screen.findByText('Some text');
    expect(text.style.maxWidth).toBe('736px');
    const page = text.parentElement as HTMLElement;
    expect(page.style.width).toBe('fit-content');
    expect(page.style.maxWidth).toBe('100%');
    const table = screen.getByRole('table');
    expect(table.style.maxWidth).toBe('');
    expect(table.parentElement?.style.maxWidth).toBe('');
  });

  it('keeps headings of every level at the readable width, so a long one does not widen the page', async () => {
    const levels = [1, 2, 3, 4, 5, 6];
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(levels.map((n) => `${'#'.repeat(n)} Heading ${n}`).join('\n\n'))),
    );
    render(<MarkdownRenderer fileUrl="blob:headings" fileName="doc.md" />);
    await screen.findByText('Heading 1');
    for (const level of levels) {
      expect(screen.getByRole('heading', { level }).style.maxWidth).toBe('736px');
    }
  });
});
