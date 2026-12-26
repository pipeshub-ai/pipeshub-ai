import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { AnswerContent } from '../answer-content';
import type { CitationMaps } from '../response-tabs/citations';

const parts = vi.hoisted(() => ({ on: true, most: 0 }));
vi.mock('../../../utils/split-long-block', async (original) => {
  const real = await original<typeof import('../../../utils/split-long-block')>();
  return {
    ...real,
    codeOfBlock: (block: string) => (parts.on ? real.codeOfBlock(block) : null),
    partsOfBlock: (block: string) => {
      const found = parts.on ? real.partsOfBlock(block) : null;
      parts.most = Math.max(parts.most, found?.length ?? 0);
      return found;
    },
  };
});
vi.mock('../../../utils/split-streaming-markdown', async (original) => {
  const real = await original<typeof import('../../../utils/split-streaming-markdown')>();
  return { ...real, splitMarkdownBlocks: (content: string) => (parts.on ? real.splitMarkdownBlocks(content) : [content]) };
});
vi.mock('../mermaid-diagram', () => ({ MermaidDiagram: ({ chart }: { chart: string }) => <div data-diagram>{chart}</div> }));
const parsed = vi.hoisted(() => ({ blocks: [] as string[] }));
vi.mock('react-markdown', async (original) => {
  const real = await original<typeof import('react-markdown')>();
  return {
    ...real,
    default: (options: Parameters<typeof real.default>[0]) => {
      parsed.blocks.push(options.children ?? '');
      return real.default(options);
    },
  };
});
const csv = vi.hoisted(() => ({ rows: [] as string[][] }));
vi.mock('../../../utils/table-csv', async (original) => ({
  ...(await original<typeof import('../../../utils/table-csv')>()),
  downloadTableCsv: (rows: string[][]) => {
    csv.rows = rows;
  },
}));

afterEach(() => cleanup());

const MAPS: CitationMaps = { citations: {}, sources: {}, sourcesOrder: [], citationsOrder: {} };

/** The page as it is drawn, but for where a table's rows are divided and the line breaks between elements, which show nothing. */
function drawn(content: string, inParts: boolean): string {
  parts.on = inParts;
  const html = renderToStaticMarkup(
    <Theme>
      <AnswerContent content={content} citationMaps={MAPS} />
    </Theme>,
  );
  return html.replace(/>\s+/g, '>').replace(/\s+</g, '<').replace(/<\/tbody><tbody>/g, '');
}

const WORDS = 'budget launch vendor contract review reader quarter forecast'.split(' ');
const words = (n: number, from = 0) => Array.from({ length: n }, (_, i) => WORDS[(i * 3 + from) % WORDS.length]).join(' ');
const many = (n: number, item: (i: number) => string, between = '\n') => Array.from({ length: n }, (_, i) => item(i + 1)).join(between);

const ANSWERS: Record<string, string> = {
  'a list': many(90, (i) => `- ${words(9, i)} number ${i}`),
  'a list with bold words, code and links': many(80, (i) => `* **Point ${i}** is \`code_${i}\`, see [the page](https://example.com/${i}) [${i}]`),
  'a numbered list from 4': many(90, (i) => `${i + 3}. ${words(8, i)}`),
  'a numbered list with lists inside': many(45, (i) => `${i}. **Step ${i}** ${words(5, i)}\n    - ${words(6, i)}\n      - ${words(4, i)}\n    - ${words(5, i)}`),
  'a list with paragraphs, spaced apart': many(30, (i) => `${i}. **Step ${i}**\n\n    ${words(14, i)}\n\n    - ${words(5, i)}\n    - ${words(5, i)}`, '\n\n'),
  'items spaced apart': many(70, (i) => `- ${words(9, i)}`, '\n\n'),
  'items of which one stands apart': `${many(60, (i) => `- ${words(9, i)}`)}\n\n- ${words(5)}\n- ${words(5)}`,
  'a list with code inside': many(70, (i) => `- Run this ${i}:\n  \`\`\`sh\n  make step-${i}\n\n  - not an item\n  \`\`\``),
  'a list with tables inside': many(30, (i) => `- **Step ${i}** ${words(5, i)}\n  | A | B |\n  |---|---|\n  | ${words(3, i)} | ${i} |\n  | ${words(2, i)} | ${i} |`),
  'a numbered list with tables inside, spaced apart': many(30, (i) => `${i}. **Step ${i}**\n\n    | A | B |\n    |---|---|\n    | ${words(3, i)} | ${i} |\n    | ${words(2, i)} | ${i} |`, '\n\n'),
  'a list and what follows it': `${many(80, (i) => `- ${words(9, i)}`)}\n\nThat is all, ${words(6)}.`,
  'a list that another one follows': `${many(60, (i) => `- ${words(9, i)}`)}\n* ${words(9)}\n* ${words(9)}`,
  'a to-do list': many(80, (i) => `- [${i % 2 ? 'x' : ' '}] ${words(8, i)}`),
  'a numbered list whose lists stand too far left': many(40, (i) => `${i}. ${words(8, i)}\n  - ${words(6, i)}`),
  'a numbered list whose lists stand too far left from 10 on': many(40, (i) => `${i}. **${words(3, i)}**\n   - ${words(8, i)}\n     - ${words(4, i)}\n   - ${words(6, i)}`),
  'the same, spaced apart, with a paragraph': many(30, (i) => `${i}. **${words(3, i)}**\n\n   ${words(12, i)}\n\n   - ${words(8, i)}\n   - ${words(6, i)}`, '\n\n'),
  'lists of every kind after one another': `Before it\n- a\n- b\n* c\n + d\n1. e\n2) f\n3) g\n\n   h\n- i\n  1. j\n - k\n\n\n1. l\n---\n* m\n* * *\n- n\n    - o\n\n    p\n> - q\n- r`,
  'numbers in the middle of sentences, and lists that go on without an indent': `It was planned for\n2024. The date then moved\n3) times.\n- a\ngoes on\n2. b\ngoes on\n7) c\n\n4. d\n\n# Plan\n5. e\n* f\n\ntext\n1. g\n2. h\n+ i`,
  'a table': `| Nr | Name | Note |\n| --- | :-: | ---: |\n${many(90, (i) => `| ${i} | **${words(2, i)}** | ${words(5, i)} \\| ${i} |`)}`,
  'a table with rows too short, too long and broken': `| A | B |\n|---|---|\n${many(90, (i) => (i % 7 ? `| ${words(4, i)}<br>${i} | ${words(3, i)} |` : i % 2 ? `| ${words(9, i)} |` : `| a | b | c ${i} |`))}`,
  'a table of which a line is no row': `| A | B |\n|---|---|\n${many(50, (i) => `| ${words(5, i)} | ${i} |`)}\nnot a row\n| x | y |`,
};

describe('a long list or table, drawn in parts', () => {
  it.each(Object.entries(ANSWERS))('%s: looks the same as drawn whole', (_name, answer) => {
    expect(drawn(answer, true)).toBe(drawn(answer, false));
  });

  it('is drawn in parts at all', () => {
    for (const name of ['a list', 'a numbered list with lists inside', 'a list with paragraphs, spaced apart', 'a list with code inside', 'a list with tables inside', 'a numbered list with tables inside, spaced apart', 'a table']) {
      parts.most = 0;
      drawn(ANSWERS[name], true);
      expect({ name, inParts: parts.most > 1 }).toEqual({ name, inParts: true });
    }
  });

  it.each(['a numbered list with lists inside', 'a numbered list whose lists stand too far left from 10 on', 'a list with paragraphs, spaced apart', 'a list with code inside', 'a list with tables inside', 'a table'])(
    '%s: looks the same wherever the writing has got to',
    (name) => {
      const answer = ANSWERS[name];
      // Near the end of the first part, letter by letter through an item or row, and here and there further on.
      const stops = [...Array.from({ length: 20 }, (_, i) => 2000 + 7 * i), 2311, 2905, 3650];
      for (const stop of stops) expect({ stop, html: drawn(answer.slice(0, stop), true) }).toEqual({ stop, html: drawn(answer.slice(0, stop), false) });
    },
  );

  it('keeps what is drawn while more is written', () => {
    parts.on = true;
    const answer = ANSWERS['a list'];
    const view = (content: string) => (
      <Theme>
        <AnswerContent content={content} citationMaps={MAPS} />
      </Theme>
    );
    const { container, rerender } = render(view(answer.slice(0, 1200)));
    const [first, second] = container.querySelectorAll('li');
    // For a moment the last line is no item's: a list with a line like that is not drawn in parts.
    rerender(view(`${answer.slice(0, 1200)}\n<`));
    rerender(view(`${answer.slice(0, 1200)}\n<b`));
    for (let end = 1300; end < answer.length; end += 100) rerender(view(answer.slice(0, end)));
    const now = container.querySelectorAll('li');
    expect(now[0]).toBe(first);
    expect(now[1]).toBe(second);
    expect(container.querySelectorAll('ul')).toHaveLength(1);
  });

  it('saves every row of a long table as CSV, its head once', () => {
    parts.on = true;
    render(
      <Theme>
        <AnswerContent content={ANSWERS['a table']} citationMaps={MAPS} />
      </Theme>,
    );
    screen.getByRole('button', { name: /csv/i }).click();
    expect(csv.rows).toHaveLength(91);
    expect(csv.rows[0]).toEqual(['Nr', 'Name', 'Note']);
    expect(csv.rows.slice(1).map((row) => Number(row[0]))).toEqual(Array.from({ length: 90 }, (_, i) => i + 1));
  });

  it('saves a table inside a long list as its own rows alone', () => {
    parts.on = true;
    render(
      <Theme>
        <AnswerContent content={ANSWERS['a list with tables inside']} citationMaps={MAPS} />
      </Theme>,
    );
    const buttons = screen.getAllByRole('button', { name: /csv/i });
    expect(buttons).toHaveLength(30);
    for (const [i, button] of [...buttons.entries()].filter(([i]) => i % 29 === 0)) {
      button.click();
      expect(csv.rows).toEqual([['A', 'B'], [words(3, i + 1), String(i + 1)], [words(2, i + 1), String(i + 1)]]);
    }
  });
});

const LINES = many(12, (i) => `const line${i} = "${words(3, i)}"; // <b>&amp; $$x$$ [${i}]`);
const CODE: Record<string, string> = {
  'with a language': `\`\`\`ts\n${LINES}\n\`\`\``,
  'with no language': `\`\`\`\n${LINES}\n\`\`\``,
  'with a language of signs': `\`\`\`c++\n${LINES}\n\`\`\``,
  'with a space before its language, and more after it': `\`\`\` js title="a.js" {1,3}\n${LINES}\n\`\`\``,
  'with a language no class can be made of': `\`\`\`js,linenos\n${LINES}\n\`\`\`\n\n\`\`\`{r}\nx\n\`\`\``,
  'between tildes, with backticks inside': `~~~md\n\`\`\`js\nx\n\`\`\`\n~~~`,
  'between longer fences': `\`\`\`\`\`md\n\`\`\`js\nx\n\`\`\`\n\`\`\`\`\`\`  `,
  'that is empty, or empty lines': `\`\`\`ts\n\`\`\`\n\n\`\`\`ts\n\n\`\`\`\n\n\`\`\`ts\n\n\n\`\`\`\n\n\`\`\`ts\n  \n\`\`\``,
  'with empty lines, tabs and indents': `\`\`\`py\n\ndef f():\n\treturn 1\n\n\n    x = "\u00a0é漢"\n\n\`\`\``,
  'that is never closed': `\`\`\`ts\n${LINES}`,
  'whose fence is indented': `  \`\`\`ts\n  const a = 1;\n    const b = 2;\n  \`\`\``,
  'with text right above and below': `Here it is:\n\`\`\`ts\n${LINES}\n\`\`\`\nThat was it.`,
  'with text right below': `\`\`\`ts\n${LINES}\n\`\`\`\nThat was it.\n\n\`\`\`ts\nx\n\`\`\`\n# Title`,
  'with a line of a no-break space right below': `\`\`\`ts\nx\n\`\`\`\n\u00a0`,
  'in a list': `- a\n\n  \`\`\`ts\n  x\n  \`\`\`\n- b\n\`\`\`ts\ny\n\`\`\``,
  'of the kinds that are drawn': `\`\`\`csv\na,b\n1,"2, 3"\n\`\`\`\n\n\`\`\`mermaid\ngraph TD; A-->B\n\`\`\`\n\n\`\`\`math\nx^2\n\`\`\``,
  'with line ends of another kind': `\`\`\`ts\r\nconst a = 1;\r\n\`\`\`\n\n\`\`\`ts\na\u2028\`\`\`\nb\n\`\`\``,
};

describe('code, which is not parsed as markdown', () => {
  it.each(Object.entries(CODE))('%s: looks the same as parsed', (_name, answer) => {
    expect(drawn(answer, true)).toBe(drawn(answer, false));
  });

  it('is not parsed at any word while it is written, and keeps its box when text comes in under it', () => {
    parts.on = true;
    const view = (content: string) => (
      <Theme>
        <AnswerContent content={content} citationMaps={MAPS} />
      </Theme>
    );
    const { container, rerender } = render(view('```ts\n```'));
    const box = container.querySelector('pre');
    parsed.blocks.length = 0;
    for (let end = 10; end < LINES.length; end += 40) rerender(view(`\`\`\`ts\n${LINES.slice(0, end)}\n\`\`\``));
    expect(parsed.blocks).toEqual([]);
    rerender(view(`\`\`\`ts\n${LINES}\n\`\`\`\nThat was it.`));
    expect(parsed.blocks).toHaveLength(1);
    expect(container.querySelector('pre')).toBe(box);
    expect(container.textContent).toContain('That was it.');
  });
});
