import { describe, it, expect, afterEach } from 'vitest';
import { render, cleanup } from '@testing-library/react';
import { renderCitedText, renderInlineMarkdown } from '../inline-markdown';

afterEach(cleanup);

const html = (node: React.ReactNode) => render(<p>{node}</p>).container.querySelector('p')!;

describe('renderInlineMarkdown', () => {
  it.each([
    'MARBLE_OTTER_LIMIT_BAR = 312',
    'type TICKET · item_type BUG · state_category in_progress',
    'größe_maß_wert',
    'call snake__case__name twice',
  ])('keeps the underscores inside a word: %s', (text) => {
    const p = html(renderInlineMarkdown(text));
    expect(p.textContent).toBe(text);
    expect(p.querySelector('em, strong')).toBeNull();
  });

  it('still renders emphasis at the edges of words', () => {
    const p = html(renderInlineMarkdown('an _italic_ and a __bold__ word, *so* **too**, (_here_).'));
    expect(p.textContent).toBe('an italic and a bold word, so too, (here).');
    expect(Array.from(p.querySelectorAll('em')).map((e) => e.textContent)).toEqual(['italic', 'so', 'here']);
    expect(Array.from(p.querySelectorAll('strong')).map((e) => e.textContent)).toEqual(['bold', 'too']);
  });
});

describe('renderCitedText', () => {
  const source = '# limits\ndef __init__(self, *args, **kwargs):\n    area = a * b * c  # `raw`';

  it.each(['code', 'listed_facts', 'record_name'])('shows %s as written', (blockType) => {
    const p = html(renderCitedText(source, blockType));
    expect(p.textContent).toBe(source);
    expect(p.children).toHaveLength(0);
  });

  it.each(['text', 'record_summary', undefined])('renders the Markdown of other text (%s)', (blockType) => {
    const p = html(renderCitedText('The **limit** is `312`.', blockType));
    expect(p.querySelector('strong')?.textContent).toBe('limit');
    expect(p.querySelector('code')?.textContent).toBe('312');
  });
});
