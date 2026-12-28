import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { MarkdownRenderer } from '../markdown-renderer';
import type { PreviewCitation } from '../../types';

vi.mock('@/app/components/theme-provider', () => ({ useThemeAppearance: () => ({ appearance: 'dark' }) }));

const FILES: Record<string, string> = {
  'blob:first': '# Plan\n\nThe first file says this.\n\n| Area | Notes |\n| --- | --- |\n| Search | A note |\n',
  'blob:second': '# Plan\n\nThe second file says that.\n',
};
const frame = () => new Promise((resolve) => requestAnimationFrame(resolve));
const cited = (content: string): PreviewCitation[] => [{ id: 'c1', content } as PreviewCitation];

describe('a Markdown preview keeps its page', () => {
  beforeEach(() => {
    // As a real download: it ends some frames after it began.
    const download = async (url: string) => {
      await frame();
      await frame();
      return new Response(FILES[url]);
    };
    vi.stubGlobal('fetch', vi.fn(download));
    vi.stubGlobal('CSS', { escape: (id: string) => id }); // jsdom has none
  });
  afterEach(() => vi.unstubAllGlobals());

  it('when something around it changes: the blocks drawn first are the ones still shown', async () => {
    const { rerender } = render(<MarkdownRenderer fileUrl="blob:first" fileName="doc.md" />);
    const text = await screen.findByText('The first file says this.');
    const cell = screen.getByText('A note');
    for (const version of [1, 2]) {
      rerender(<MarkdownRenderer fileUrl="blob:first" fileName="doc.md" citationClickVersion={version} />);
      expect(text.isConnected).toBe(true);
      expect(cell.isConnected).toBe(true);
    }
  });

  it('and its highlight, when the reader clicks a citation again', async () => {
    const citations = cited('first file says');
    const preview = (version: number) => (
      <MarkdownRenderer fileUrl="blob:first" fileName="doc.md" citations={citations} citationClickVersion={version} />
    );
    const { container, rerender } = render(preview(0));
    const mark = await waitFor(() => {
      const found = container.querySelector('.highlight-c1');
      expect(found?.textContent).toBe('first file says');
      return found!;
    });
    rerender(preview(1));
    expect(mark.isConnected).toBe(true);
  });

  it('until another file is shown, whose text replaces the highlighted one', async () => {
    const preview = (url: string, says: string) => <MarkdownRenderer fileUrl={url} fileName="doc.md" citations={cited(says)} />;
    const { container, rerender } = render(preview('blob:first', 'The first file says this.'));
    await waitFor(() => expect(container.querySelector('.highlight-c1')).not.toBeNull());
    rerender(preview('blob:second', 'The second file says that.'));
    await waitFor(() => expect(container.querySelector('.highlight-c1')?.textContent).toBe('The second file says that.'));
    expect(container.textContent).not.toContain('first file');
    expect(screen.queryByRole('table')).toBeNull();
  });
});
