import React from 'react';
import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, cleanup, fireEvent } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { AnswerContent } from '../answer-content';
import * as csv from '../../../utils/table-csv';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

// No JSX here — see the same note in agent-activity.test.tsx.
const h = React.createElement;

// A list the server writes into an answer (backend `server_lists.py`): a record's text as `plain_cell` puts it there,
// with U+200B between two characters that would start a link, HTML or a formula.
const B = '\u200b';
const TITLES: ReadonlyArray<readonly [written: string, read: string]> = [
  ['[ENG-1] Restyle the toolbar', '[ENG-1] Restyle the toolbar'],
  ['Pay \\| now', 'Pay | now'],
  [`[click]${B}(https:${B}//evil.example/?d=1)`, '[click](https://evil.example/?d=1)'],
  [`<${B}img src=x onerror=y> a < b`, '<img src=x onerror=y> a < b'],
  ['\\*\\*bold\\*\\* \\`code\\` \\~\\~gone\\~\\~ snake_case', '**bold** `code` ~~gone~~ snake_case'],
  [`&${B}lt;b&${B}gt; R&D`, '&lt;b&gt; R&D'],
  [`$${B}$x$${B}$ costs $5`, '$$x$$ costs $5'],
  [`\\${B}[x\\${B}] \\${B}(y\\${B})`, '\\[x\\] \\(y\\)'],
  [`www${B}.evil.example a@${B}b.example`, 'www.evil.example a@b.example'],
  [`[a]${B}[b] [${B}^1] [${B}[list L1-0000 \\| key=Key]]`, '[a][b] [^1] [[list L1-0000 | key=Key]]'],
];

const list = (titles: readonly string[]): string =>
  [
    `There are ${titles.length} tickets:`,
    '',
    '| Ticket | Status |',
    '|---|---|',
    ...titles.map((title, i) => `| ${title} [${i + 1}](https://app.example/record/r${i}?cited=listing) | In Progress |`),
    '',
    `1–${titles.length} / 2000`,
  ].join('\n');

const draw = (content: string, isStreaming = false) =>
  render(h(Theme, null, h(AnswerContent, { content, isStreaming })));

/** Without the citation chip: its number and the name of its icon. */
const firstCells = (container: HTMLElement): string[] =>
  Array.from(container.querySelectorAll('tbody tr')).map((row) =>
    (row.querySelector('td')?.textContent ?? '').replaceAll(B, '').replace(/ \d+[a-z_]*$/, ''),
  );

describe('AnswerContent — a list the server wrote', () => {
  it.each([true, false])('reads every title as the words it is (streaming: %s)', (streaming) => {
    const { container } = draw(list(TITLES.map(([written]) => written)), streaming);
    expect(firstCells(container)).toEqual(TITLES.map(([, read]) => read));
    expect(container.querySelectorAll('tbody tr td').length).toBe(TITLES.length * 2);
    const body = container.querySelector('tbody') as HTMLElement;
    expect(body.querySelectorAll('img, code, strong, em, del, .katex').length).toBe(0);
    expect(body.innerHTML).not.toContain('href="https://evil');
    expect(body.innerHTML).not.toMatch(/href="(http:\/\/www|mailto)/);
  });

  it('draws all 500 rows, and its CSV holds them all', () => {
    const saved = vi.spyOn(csv, 'downloadTableCsv').mockImplementation(() => undefined);
    const titles = Array.from({ length: 500 }, (_, i) => `[ENG-${i}] Part ${i}`);
    const { container } = draw(list(titles));
    // The number of the citation stands behind the title.
    expect(container.querySelectorAll('tbody tr').length).toBe(500);
    expect(container.textContent).toContain('[ENG-499] Part 499');
    expect(container.textContent).toContain('1–500 / 2000');
    const button = Array.from(container.querySelectorAll('button')).find((b) => b.textContent?.includes('download'));
    fireEvent.click(button as HTMLElement);
    expect(saved.mock.calls[0]?.[0]).toHaveLength(501);
  });

  it('shows the rows that have come while the list is being written', () => {
    const whole = list(Array.from({ length: 60 }, (_, i) => `[ENG-${i}] Part ${i}`));
    const { container } = draw(whole.slice(0, whole.indexOf('| [ENG-50]')), true);
    expect(container.querySelectorAll('tbody tr').length).toBe(50);
  });
});
