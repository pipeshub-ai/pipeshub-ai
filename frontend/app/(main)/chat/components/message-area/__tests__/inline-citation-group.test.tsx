import React from 'react';
import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, cleanup, fireEvent } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { AnswerContent } from '../answer-content';
import type { CitationData, CitationMaps } from '../response-tabs/citations';

vi.mock('@/app/(main)/workspace/connectors/demo-data/use-demo-data', async (original) => ({
  ...(await original<object>()),
  useIsDemoSource: (id?: string | null) => id === 'demo',
}));

afterEach(() => cleanup());

const h = React.createElement;

function makeCitationMaps(n: number, over: Partial<CitationData> = {}): CitationMaps {
  const maps: CitationMaps = { citations: {}, sources: { r1: 'c1' }, sourcesOrder: ['r1'], citationsOrder: {} };
  for (let i = 1; i <= n; i += 1) {
    const citation: CitationData = {
      citationId: `c${i}`,
      content: `snippet ${i}`,
      chunkIndex: i,
      recordId: 'r1',
      recordName: 'handbook.pdf',
      connector: 'ONEDRIVE',
      recordType: 'FILE',
      webUrl: 'https://example.com/handbook.pdf',
      mimeType: 'application/pdf',
      extension: 'pdf',
      previewRenderable: true,
      hideWeburl: false,
      citationType: 'vectordb|document',
      ...over,
    };
    maps.citations[`c${i}`] = citation;
    maps.citationsOrder[i] = `c${i}`;
  }
  return maps;
}

function renderMarkers(n: number, over?: Partial<CitationData>) {
  const markers = Array.from({ length: n }, (_, i) => `[${i + 1}]`).join('');
  return render(
    h(Theme, null, h(AnswerContent, { content: `Leave policy${markers}.`, citationMaps: makeCitationMaps(n, over), isStreaming: false })),
  );
}

const circleLabels = (el: HTMLElement) =>
  Array.from(el.querySelectorAll('[aria-haspopup="dialog"]')).map((c) => c.textContent);

describe('InlineCitationGroup overflow', () => {
  it('shows two circles and a +N chip for four same-record citations, all of them after expanding', () => {
    const { container, getByText } = renderMarkers(4);
    expect(circleLabels(container)).toEqual(['1', '2']);

    fireEvent.click(getByText('+2'));

    expect(circleLabels(container)).toEqual(['1', '2', '3', '4']);
    expect(container.textContent).not.toContain('+2');
  });

  it('shows no chip when the group fits', () => {
    const { container } = renderMarkers(2);
    expect(circleLabels(container)).toEqual(['1', '2']);
    expect(container.textContent).not.toMatch(/\+\d/);
  });
});

describe('citation number hit area', () => {
  it('gives each number its own named button with the pill hit area, not the 44px touch-hit', () => {
    const { container } = renderMarkers(2);
    const numbers = container.querySelectorAll('[aria-haspopup="dialog"]');
    expect(numbers.length).toBe(2);
    numbers.forEach((n, i) => {
      expect(n.tagName).toBe('BUTTON');
      expect(n.classList.contains('citation-pill')).toBe(true);
      expect(n.classList.contains('touch-hit')).toBe(false);
      expect(n.getAttribute('aria-label')).toContain(String(i + 1));
    });
    expect(container.querySelector('a')).toBeNull();
  });
});

describe('a single pill is named by the words drawn on it, in their order (WCAG 2.5.3)', () => {
  const words = (text: string | null) => (text ?? '').replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
  const pill = (over: Partial<CitationData>) => renderMarkers(1, over).container.querySelector('[data-citation-pill]') as HTMLElement;
  /** What the pill draws, as one line of text; its icon draws no words. */
  const drawn = (el: HTMLElement) => words([...el.childNodes].filter((c) => !(c instanceof Element && c.hasAttribute('aria-hidden'))).map((c) => c.textContent).join(''));

  it.each<[string, Partial<CitationData>, string, string | null]>([
    ['a short name', {}, 'handbook 1', null],
    ['a long name, cut', { recordName: 'Billing templates – Acme invoices.pdf' }, 'Billing templates Acme 1', 'Billing templates – Acme invoices'],
    ['a sample source', { connectorId: 'demo' }, 'handbook Demo 1', null],
  ])('%s', (_, over, expected, title) => {
    const el = pill(over);
    expect(drawn(el)).toBe(expected);
    expect(words(el.getAttribute('aria-label'))).toBe(`Citation 1 ${expected}`);
    expect(el.getAttribute('title')).toBe(title);
  });
});

describe('citation number chip', () => {
  it('sets each number in a round 16px brand chip with a hairline edge, in a single pill and in a group', () => {
    const single = renderMarkers(1).container;
    const pill = single.querySelector('[data-citation-pill]') as HTMLElement;
    expect(pill.style.paddingInline).toBe('var(--space-1)');
    const chips = [pill.lastElementChild as HTMLElement];
    cleanup();
    chips.push(renderMarkers(2).container.querySelector('.citation-number-circle') as HTMLElement);
    for (const chip of chips) {
      expect(chip.textContent).toBe('1');
      expect(chip.style.height).toBe('var(--space-4)');
      expect(chip.style.borderRadius).toBe('var(--radius-thumb)');
      expect(chip.style.border).toContain('var(--accent-a6)');
      expect(chip.style.fontWeight).toBe('var(--font-weight-bold)');
    }
  });
});
