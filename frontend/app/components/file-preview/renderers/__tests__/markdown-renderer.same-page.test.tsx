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
    const scrolled = vi.fn();
    Element.prototype.scrollIntoView = scrolled; // jsdom has none
    const citations = cited('first file says');
    // The panels pass a new handler on every render.
    const preview = (version: number) => (
      <MarkdownRenderer fileUrl="blob:first" fileName="doc.md" citations={citations} activeCitationId="c1"
        citationClickVersion={version} onHighlightClick={() => {}} />
    );
    const { container, rerender } = render(preview(0));
    // The scroll comes after the delayed part of a click, so waiting for it waits for that part.
    await waitFor(() => expect(scrolled).toHaveBeenCalledTimes(1));
    const mark = container.querySelector('.highlight-c1')!;
    expect(mark.textContent).toBe('first file says');
    rerender(preview(1));
    await waitFor(() => expect(scrolled).toHaveBeenCalledTimes(2));
    await frame();
    await frame();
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

  it('and a file that opens before the last one is highlighted gets its own highlight', async () => {
    // Frames run by hand, so the first file's highlighting is still waiting when the second file is shown.
    const waiting = new Map<number, FrameRequestCallback>();
    let last = 0;
    vi.stubGlobal('fetch', vi.fn(async (url: string) => new Response(FILES[url])));
    vi.stubGlobal('requestAnimationFrame', (run: FrameRequestCallback) => { waiting.set(++last, run); return last; });
    vi.stubGlobal('cancelAnimationFrame', (id: number) => waiting.delete(id));
    const citations: PreviewCitation[] = [{ id: 'c1', content: 'file says' } as PreviewCitation];
    const preview = (url: string) => <MarkdownRenderer fileUrl={url} fileName="doc.md" citations={citations} />;
    const { container, rerender } = render(preview('blob:first'));
    await waitFor(() => expect(waiting.size).toBe(1));
    rerender(preview('blob:second'));
    await screen.findByText('The second file says that.');
    // The text can be on the page a moment before its highlighting is asked for.
    await waitFor(() => {
      const due = [...waiting.values()];
      waiting.clear();
      due.forEach((run) => run(0));
      expect(container.querySelector('.highlight-c1')?.textContent).toBe('file says');
    });
  });

  it('and is neither highlighted nor scrolled for a file that is still downloading', async () => {
    const scrolled = vi.fn();
    Element.prototype.scrollIntoView = scrolled;
    let arrive = () => {};
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url === 'blob:second') await new Promise<void>((resolve) => { arrive = resolve; });
      return new Response(FILES[url]);
    }));
    const { container, rerender } = render(<MarkdownRenderer fileUrl="blob:first" fileName="doc.md" />);
    await screen.findByText('The first file says this.');
    rerender(<MarkdownRenderer fileUrl="blob:second" fileName="doc.md" citations={cited('file says')} activeCitationId="c1" />);
    await new Promise((resolve) => setTimeout(resolve, 250)); // past the click's delay of 150 ms
    expect(container.querySelector('.highlight-c1')).toBeNull();
    expect(scrolled).not.toHaveBeenCalled();
    arrive();
    await waitFor(() => expect(scrolled).toHaveBeenCalled());
    expect(container.querySelector('.highlight-c1')?.parentElement?.textContent).toBe('The second file says that.');
  });

  it('and a slow download never replaces the file opened after it', async () => {
    let arrive = () => {};
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url === 'blob:first') await new Promise<void>((resolve) => { arrive = resolve; });
      return new Response(FILES[url]);
    }));
    const { container, rerender } = render(<MarkdownRenderer fileUrl="blob:first" fileName="doc.md" />);
    rerender(<MarkdownRenderer fileUrl="blob:second" fileName="doc.md" />);
    await screen.findByText('The second file says that.');
    arrive();
    await frame();
    await frame();
    expect(container.textContent).toContain('second file');
    expect(container.textContent).not.toContain('first file');
  });
});
