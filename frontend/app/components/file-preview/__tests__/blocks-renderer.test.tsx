import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, waitFor } from '@testing-library/react';
import { BlocksRenderer, piecesOf, withoutMarks } from '../renderers/blocks-renderer';
import { getRendererType, offersPreview } from '../utils';

vi.mock('@/app/components/theme-provider', () => ({ useThemeAppearance: () => ({ appearance: 'light' }) }));

const md = (data: string, more = {}) => ({ type: 'text', sub_type: 'paragraph', format: 'markdown', data, ...more });

async function show(body: unknown) {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(typeof body === 'string' ? body : JSON.stringify(body))));
  const { container } = render(<BlocksRenderer fileUrl="blob:x" fileName="Part 01" />);
  await waitFor(() => expect(container.textContent).not.toContain('Loading'));
  return container;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('BlocksRenderer', () => {
  it('is chosen by the stored type, whatever the name says', () => {
    expect(getRendererType('application/blocks', 'pipeshub-flaky-tests.md')).toBe('blocks');
  });

  it('is offered from a search result, but not for a connector page that has none', () => {
    const pushed = { connector: 'KB', mimeType: 'application/blocks', previewRenderable: true };
    expect(offersPreview(pushed)).toBe(true);
    expect(offersPreview({ ...pushed, connector: 'NOTION', previewRenderable: false })).toBe(false);
    expect(offersPreview({ ...pushed, connector: 'JIRA', recordType: 'TICKET' })).toBe(false);
    expect(offersPreview({ connector: 'KB', recordType: 'FILE' })).toBe(true);
    expect(offersPreview({ connector: 'WEB', recordType: 'FILE' })).toBe(false);
  });

  it('shows prompts and answers as text, and commands as code', async () => {
    const page = await show({ blocks: [
      md('Fix login', { sub_type: 'heading' }), md('User: why is the push **refused**?'), md('Claude: the token lacks a scope'),
      { type: 'text', sub_type: 'code', format: 'code', data: 'git push **origin** main' },
    ] });
    expect(page.querySelector('h2')?.textContent).toBe('Fix login');
    expect(page.querySelector('strong')?.textContent).toBe('refused');
    expect(page.textContent).toContain('User: why is the push refused?');
    expect(page.querySelector('pre')?.textContent).toBe('git push **origin** main');
  });

  it.each([
    ['** The push failed because my login lacks the `workflow` scope.', 'The push failed because my login lacks the workflow scope.'],
    ['git push **origin** `main`', 'git push **origin** `main`'],
  ])('marks the quoted passage: %s', async (quote, marked) => {
    vi.stubGlobal('CSS', { escape: (s: string) => s }); // not in jsdom
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ blocks: [
      md('Claude: Intro.\n\n**Done.** The push failed because my login lacks the `workflow` scope. ' + 'More words follow here. '.repeat(9)),
      { type: 'text', format: 'code', data: '$ git push **origin** `main`' },
    ] }))));
    const { container } = render(<BlocksRenderer fileUrl="blob:x" fileName="Part 01" citations={[{ id: 'c1', content: quote }]} />);
    await waitFor(() => expect(container.querySelector('.highlight-c1')).not.toBeNull());
    expect([...container.querySelectorAll('.highlight-c1')].map((e) => e.textContent).join('')).toBe(marked);
  });

  it('takes the marks off a quote', () => {
    expect(withoutMarks('User: - **Search:** see [the docs](https://x.test/a) and `a_b`')).toBe('Search: see the docs and a_b');
  });

  it.each([
    ['*critical failure* and _slow_ and __loud__ and ~~old~~', 'critical failure and slow and loud and old'],
    ['set `a_b *c* ~~d~~` in snake_case_name, 2 * 3 * 4', 'set a_b *c* ~~d~~ in snake_case_name, 2 * 3 * 4'],
  ])('takes emphasis off a quote, not off code or plain characters: %s', (quote, shown) => {
    expect(withoutMarks(quote)).toBe(shown);
  });

  it('stays quick on a quote full of underscores or asterisks', () => {
    const names = Array.from({ length: 2000 }, (_, i) => `mcp__github__tool${i}`).join(', ');
    const started = performance.now();
    expect(withoutMarks(`Allowed _meta tools: ${names}`)).toBe(`Allowed _meta tools: ${names}`);
    for (const c of ['_', '_a', ' _a', '*', '*a', ' *a', '[', '`', '~', '- ', '**']) withoutMarks(c.repeat(5000));
    expect(performance.now() - started).toBeLessThan(2000); // the expression this replaced took that long for 12 names
  });

  it('marks one passage per citation, and unmarks it', async () => {
    vi.stubGlobal('CSS', { escape: (s: string) => s });
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ blocks: [md('the same words'), md('the same words')] }))));
    const view = (citations: { id: string; content: string }[]) => <BlocksRenderer fileUrl="blob:x" fileName="Part 01" citations={citations} />;
    const { container, rerender } = render(view([{ id: 'c1', content: 'the same words' }]));
    await waitFor(() => expect(container.querySelectorAll('.highlight-c1')).toHaveLength(1));
    rerender(view([{ id: 'c2', content: 'the same words' }]));
    await waitFor(() => expect(container.querySelectorAll('.highlight-c2')).toHaveLength(1));
    expect(container.querySelector('.highlight-c1')).toBeNull();
  });

  it('keeps the format of the text a group holds', async () => {
    const page = await show({ block_groups: [{ type: 'text_section', format: 'html', data: '<h2>Plan</h2>' }], blocks: [] });
    expect(page.querySelector('h2')?.textContent).toBe('Plan');
    expect(page.textContent).not.toContain('<h2>');
  });

  it('shows a group with no blocks where it is listed', () => {
    const pieces = piecesOf(JSON.stringify({
      block_groups: [{ data: 'Intro' }, { name: 'Details' }, { data: 'Between' }, { name: 'More' }, { data: 'End' }],
      blocks: [md('one', { parent_index: 1 }), md('two', { parent_index: 3 })],
    }));
    expect(pieces.map((p) => (p.kind === 'title' ? p.text : p.kind === 'block' ? p.block.data : ''))).toEqual(
      ['Intro', 'Details', 'one', 'Between', 'More', 'two', 'End'],
    );
  });

  it('gives plain text its heading, quote or list, and reads no Markdown in it', async () => {
    const txt = (data: string, sub_type: string) => ({ type: 'text', format: 'txt', sub_type, data });
    const page = await show({ blocks: [txt('# 1 *a*', 'heading'), txt('*b*', 'quote'), txt('*c*', 'list_item')] });
    expect(page.querySelector('h2')?.textContent).toBe('# 1 *a*');
    expect(page.querySelector('blockquote')?.textContent).toBe('*b*');
    expect(page.querySelector('li')?.textContent).toBe('*c*');
    expect(page.querySelector('em')).toBeNull();
  });

  it('keeps an unclosed fence, comment or tag inside its own block', async () => {
    const page = await show({ blocks: [md('```\nnever closed'), md('<!-- never closed'), md('use <Foo> here'), md('**after**')] });
    expect(page.querySelector('strong')?.textContent).toBe('after');
    expect(page.textContent).toContain('use <Foo> here');
  });

  it('runs nothing a record holds', async () => {
    const page = await show({ blocks: [
      md('<img src=x onerror=alert(1)> [x](javascript:alert(1))'),
      md('<img src=x onerror=alert(1)><script>alert(1)</script><b>ok</b>', { format: 'html' }),
    ] });
    expect(page.querySelector('script, [onerror]')).toBeNull();
    expect(page.querySelector('a')?.getAttribute('href') ?? '').not.toContain('javascript');
    expect(page.querySelector('b')?.textContent).toBe('ok');
  });

  it('puts the rows of one table together, under its group and header', () => {
    const row = (cells: string[], more = {}) => ({ type: 'table_row', parent_index: 1, data: { cells }, ...more });
    const pieces = piecesOf(JSON.stringify({
      block_groups: [{ type: 'text_section', name: 'Plan' }, { type: 'table', parent_index: 0, table_metadata: { column_names: ['a', 'b'] } }],
      blocks: [row(['1', '2']), row(['3', '4']), md('end')],
    }));
    expect(pieces).toMatchObject([
      { kind: 'title', text: 'Plan' }, { kind: 'table', header: ['a', 'b'], rows: [['1', '2'], ['3', '4']] }, { kind: 'block' },
    ]);
  });

  it('survives a record with nothing in it and groups that point at each other', () => {
    expect(piecesOf('{}')).toEqual([]);
    expect(piecesOf('null')).toEqual([]);
    expect(piecesOf(JSON.stringify({ block_groups: [{ name: 'a', parent_index: 1 }, { name: 'b', parent_index: 0 }], blocks: [] }))).toHaveLength(2);
  });
});
