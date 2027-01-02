import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { Tile } from '../components/tile';
import type { TileState } from '../refresh';
import type { TileDefinition, TileDescription, TileReason, TileResult } from '../types';
import { result, tile } from './fixtures';

Object.defineProperty(window, 'matchMedia', {
  configurable: true,
  writable: true,
  value: (query: string) => ({ matches: false, media: query, addEventListener: () => {}, removeEventListener: () => {} }),
});

afterEach(cleanup);

const STATE: TileState = { result: null, checkedAt: null, loading: false, failure: null, loadingMore: false, moreFailed: false };
const SAID: TileDescription = {
  tile: 't1',
  status: 'ok',
  namesNothingYouCanOpen: false,
  sentence: [{ text: 'The number of records in ', kind: 'plain' }, { text: 'Payments', kind: 'container' }],
};

function show(
  shown: Partial<TileResult> | null,
  { definition = {}, state = {}, said = {}, timezone = 'Europe/Berlin', onRetry = () => {}, onShowMore = () => {} }: {
    definition?: Partial<TileDefinition>;
    state?: Partial<TileState>;
    said?: Partial<TileDescription>;
    timezone?: string;
    onRetry?: () => void;
    onShowMore?: () => void;
  } = {},
) {
  const { container } = render(
    <Theme>
      <Tile
        definition={tile({ id: 't1', title: 'Past due', ...definition })}
        description={{ ...SAID, ...said }}
        state={{ ...STATE, result: shown && result('t1', { type: definition.type ?? 'number', ...shown }), checkedAt: shown && Date.now(), ...state }}
        timezone={timezone}
        onRetry={onRetry}
        onShowMore={onShowMore}
      />
    </Theme>,
  );
  return container;
}

const figure = () => screen.queryByTestId('tile-figure')?.textContent ?? null;

describe('a tile says what state it is in', () => {
  it('first load: a placeholder, and no number', () => {
    const page = show(null, { state: { loading: true } });
    expect(page.querySelector('[aria-busy="true"]')).toBeTruthy();
    expect(figure()).toBeNull();
  });

  it('refreshing: the values stay', () => {
    show({ value: 7 }, { state: { loading: true } });
    expect(figure()).toBe('7');
  });

  it('nothing matches, with every candidate checked: good news, and what was counted in words', () => {
    const page = show({ value: 0, total: 0 });
    expect(figure()).toBe('0');
    expect(screen.getByText('Nothing matches.')).toBeTruthy();
    expect(page.querySelector('[data-tone="good"]')).toBeTruthy();
    expect(screen.getByText(/The number of records in/)).toBeTruthy();
  });

  it.each(['number', 'bar', 'table'] as const)('nothing found while records were not counted, as their source does not keep the field: no good news and no 0 (%s)', (type) => {
    const page = show({ value: 0, total: 0, neverCarried: { due: 500 }, lacking: { points: 3 } }, { definition: { type } });
    expect(page.querySelector('[data-tone="quiet"]')!.textContent).toContain('Not counted, as Due is not kept for them: 500');
    expect(page.querySelector('[data-tone="good"]')).toBeNull();
    expect(screen.queryByText('Nothing matches.')).toBeNull();
    expect(figure()).toBeNull();
    expect(screen.getAllByText(/Due is not kept/)).toHaveLength(1);
    expect(screen.getByText('Not counted, without a value for Points: 3')).toBeTruthy();
  });

  it('could not refresh: the values, since when, and a way to try again', () => {
    const onRetry = vi.fn();
    show({ value: 7 }, { state: { failure: 'unavailable', checkedAt: new Date(2026, 5, 14, 14, 2).getTime() }, onRetry });
    expect(figure()).toBe('7');
    expect(screen.getByText(/^Could not refresh\. Values from (14:02|2:02\sPM)\.$/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['too_slow', 'This took too long. Try again.'],
    ['unavailable', 'This could not be read. Try again.'],
  ] as const)('%s with nothing to keep: says so', (failure, words) => {
    show(null, { state: { failure } });
    expect(screen.getByText(words)).toBeTruthy();
    expect(figure()).toBeNull();
  });

  it('names something that cannot be opened: says so beside whatever is counted, and offers no edit', () => {
    const page = show({ value: 7 }, { said: { namesNothingYouCanOpen: true } });
    expect(figure()).toBe('7');
    expect(screen.getByText("This tile uses something you can't open.")).toBeTruthy();
    expect(page.textContent).not.toMatch(/edit/i);
    cleanup();
    show({ status: 'partial', reason: 'nothing_visible', value: null, total: undefined }, { said: { namesNothingYouCanOpen: true } });
    expect(screen.getByText('Nothing here that you can open.')).toBeTruthy();
    expect(screen.getByText("This tile uses something you can't open.")).toBeTruthy();
  });

  it('a tile the server set aside when it was described gives the reason', () => {
    show(null, { said: { status: 'unsupported', reason: 'limited_to_folders', sentence: undefined } });
    expect(screen.getByText('Your access is limited to certain folders or files, so this cannot be counted for you.')).toBeTruthy();
  });

  it('keeps the sentence of the description when an answer comes without one', () => {
    show({ value: 0, total: 0, sentence: undefined });
    expect(screen.getByText(/The number of records in/)).toBeTruthy();
  });

  it('a tile of a newer version, of which only the id is known', () => {
    show(null, { definition: { type: undefined, title: undefined }, said: { status: 'unsupported', reason: 'newer_version' } });
    expect(screen.getByText('This tile needs a newer version of PipesHub.')).toBeTruthy();
  });

  const NO_NUMBER: [TileResult['status'], TileReason, string][] = [
    ['partial', 'unfinished', 'Not finished checking. Try again.'],
    ['partial', 'undecided', 'Some records could not be judged, so there is no number to show.'],
    ['partial', 'nothing_visible', 'Nothing here that you can open.'],
    ['partial', 'no_account_matched', 'We could not match you to an account in your connected apps, so nothing can be counted for you.'],
    ['failed', 'too_broad', 'This covers too many records. Narrow the filter.'],
    ['unsupported', 'switched_off', 'Record queries are turned off in this workspace.'],
    ['unsupported', 'people_not_allowed', 'Counting by person is not allowed in this workspace.'],
    ['unsupported', 'store_cannot_answer', 'This workspace cannot count this yet.'],
    ['unsupported', 'limited_to_folders', 'Your access is limited to certain folders or files, so this cannot be counted for you.'],
    ['unsupported', 'collection_and_folder', "This combines a collection with a folder, project or space. They can't be counted together."],
    ['unsupported', 'newer_version', 'This tile needs a newer version of PipesHub.'],
    ['unsupported', 'needs_repair', 'A person or place this counted by was taken out. It counts nothing until its filter is repaired.'],
  ];
  it.each(NO_NUMBER)('%s, %s: its words, never a number, never good news', (status, reason, words) => {
    const page = show({ status, reason, value: null, total: undefined });
    expect(screen.getByText(words)).toBeTruthy();
    expect(figure()).toBeNull();
    expect(page.textContent).not.toMatch(/\d/);
    expect(page.querySelector('[data-tone="good"]')).toBeNull();
  });

  it('a count found so far stands beside the words and is never drawn as the value', () => {
    show({ status: 'partial', reason: 'unfinished', value: null, total: undefined, lowerBound: 1234 });
    expect(screen.getByText('Too many records to finish checking. Narrow the filter.')).toBeTruthy();
    expect(screen.getByText('Found so far: 1,234')).toBeTruthy();
    expect(figure()).toBeNull();
  });

  it('at least: the number is marked, and how to get an exact one is said', () => {
    show({ status: 'partial', reason: 'at_least', value: 20000, total: 20000, undecided: 40 });
    expect(figure()).toBe('At least 20,000');
    expect(screen.getByText('Narrow the filter for an exact number.')).toBeTruthy();
    expect(screen.getByText('Could not be judged: 40')).toBeTruthy();
  });

  it('at least, since a source could not be read: that is said, and not to narrow the filter', () => {
    show({ status: 'partial', reason: 'at_least', value: 8, total: 8, leftOut: true });
    expect(figure()).toBe('At least 8');
    expect(screen.getByText('Not every source you can open records in could be read.')).toBeTruthy();
    expect(screen.queryByText(/Narrow/)).toBeNull();
  });

  it('nothing to show, since a source could not be read: that is said, with what was found so far', () => {
    show({ status: 'partial', reason: 'unfinished', value: null, total: undefined, lowerBound: 8, leftOut: true });
    expect(screen.getByText('Not every source you can open records in could be read.')).toBeTruthy();
    expect(screen.getByText('Found so far: 8')).toBeTruthy();
    expect(screen.queryByText(/Narrow/)).toBeNull();
    expect(figure()).toBeNull();
  });

  it('a source being read again: the number with its warning', () => {
    show({ status: 'partial', reason: 'source_unsettled', value: 6, total: 6 });
    expect(figure()).toBe('6');
    expect(screen.getByText('A source is being read again, so this can still change.')).toBeTruthy();
  });

  it.each(['at_least', 'source_unsettled', 'unfinished', 'undecided'] as const)('a 0 that is not finished (%s) is never shown as 0', (reason) => {
    const page = show({ status: 'partial', reason, value: 0, total: 0 });
    expect(figure()).toBeNull();
    expect(page.textContent).not.toMatch(/\b0\b/);
  });

  it('a state of a newer server: no number', () => {
    show({ status: 'surprising' as never, reason: 'whatever' as never, value: 5 });
    expect(figure()).toBeNull();
    expect(screen.getByText('This tile needs a newer version of PipesHub.')).toBeTruthy();
    cleanup();
    show({ status: 'partial', reason: 'whatever' as never, value: 5 });
    expect(figure()).toBeNull();
    cleanup();
    show({ status: 'ok', reason: 'whatever' as never, value: 5, total: 5 });
    expect(figure()).toBeNull();
    expect(screen.getByText('This tile needs a newer version of PipesHub.')).toBeTruthy();
  });

  it('the same words whatever the server says beside "nothing you can open"', () => {
    const plain = show({ status: 'partial', reason: 'nothing_visible', value: null, total: undefined }).textContent;
    cleanup();
    const more = show({ status: 'partial', reason: 'nothing_visible', value: null, total: 3, undecided: 4, lowerBound: 2, archivedNotCounted: 9 }).textContent;
    expect(more).toBe(plain);
  });

  it('a sum over records of which some hold no number', () => {
    show({ value: 6.5, total: 100, withoutNumber: 60 }, { definition: { measure: { op: 'sum', field: 'points' } } });
    expect(figure()).toBe('6.5');
    expect(screen.getByText('No value for Points: 60 of 100')).toBeTruthy();
  });

  it('no values beside so many records', () => {
    show({ value: null, total: 5, withoutNumber: 5 }, { definition: { measure: { op: 'avg', field: 'points' } } });
    expect(screen.getByText('No values')).toBeTruthy();
    expect(screen.getByText('No value for Points: 5 of 5')).toBeTruthy();
    expect(figure()).toBeNull();
  });

  it('what was left out is said', () => {
    show({ value: 7, total: 7, lacking: { due: 3 }, neverCarried: { due: 12 }, archivedNotCounted: 2 });
    expect(screen.getByText('Not counted, without a value for Due: 3')).toBeTruthy();
    expect(screen.getByText('Not counted, as Due is not kept for them: 12')).toBeTruthy();
    expect(screen.getByText('Archived, not counted: 2')).toBeTruthy();
  });

  it('what others wrote stands apart from our words in the sentence', () => {
    show({ value: 0, total: 0 });
    const name = screen.getByText('Payments');
    expect(name.tagName).toBe('BDI');
    expect(name.parentElement!.textContent).toBe('“Payments”');
  });
});

describe('a text tile', () => {
  it('is the author’s plain text, never markup', () => {
    const page = show(null, { definition: { type: 'text', text: 'One\n\n<b>two</b> [x](javascript:alert(1))' } });
    expect(page.querySelector('b, a')).toBeNull();
    expect(page.textContent).toContain('<b>two</b> [x](javascript:alert(1))');
  });
});

const row = (id: string, over = {}) => ({ id, title: `Ticket ${id}`, url: `/record/${id}`, app: 'Jira', cells: { priority: 'HIGHEST', due: '2026-05-03', labels: ['a', 'b'], updated: null }, ...over });

describe('a small number', () => {
  it.each([[0.004, '0.004'], [-0.004, '-0.004'], [-0, '0'], [1234.567, '1,234.57']])('%s is written %s', (value, words) => {
    show({ value, total: 5 }, { definition: { measure: { op: 'avg', field: 'points' } } });
    expect(figure()).toBe(words);
  });
});

describe('a table tile', () => {
  const definition: Partial<TileDefinition> = { type: 'table', columns: ['title', 'priority', 'due', 'labels', 'updated'], rows: 2 };

  it('shows its columns, the rows and how many of how many', () => {
    const onShowMore = vi.fn();
    show({ value: 312, total: 312, rows: [row('r1'), row('r2')], nextPageMark: 'm' }, { definition, onShowMore });
    const table = screen.getByRole('table', { name: 'Past due' });
    expect(within(table).getAllByRole('columnheader').map((c) => c.textContent)).toEqual(['Title', 'Priority', 'Due', 'Labels', 'Updated']);
    const link = within(table).getByRole('link', { name: 'Ticket r1' });
    expect(link.getAttribute('href')).toBe('/record/r1');
    const cells = within(within(table).getAllByRole('row')[1]).getAllByRole('cell').map((c) => c.textContent);
    expect(cells).toEqual(['Highest', '3 May 2026', 'a, b', '–No value']);
    expect(screen.getByText('2 of 312')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Show more' }));
    expect(onShowMore).toHaveBeenCalledTimes(1);
  });

  it('links inside the product only', () => {
    show({ value: 2, total: 2, rows: [row('r1', { url: 'https://elsewhere.example/login' }), row('r2', { url: '//elsewhere.example' })] }, { definition });
    expect(screen.queryByRole('link')).toBeNull();
    expect(screen.getByText('Ticket r1')).toBeTruthy();
  });

  it('writes a moment in the zone of the answer, a day as that day, and leaves alone what only looks like one', () => {
    const cells = { created: '2026-05-03T20:30:00Z', due: '2026-05-03', labels: ['2026-13-45', '2026-05-03'] };
    show({ value: 1, total: 1, rows: [row('r1', { cells })] }, { definition: { type: 'table', columns: ['created', 'due', 'labels'] }, timezone: 'Asia/Tokyo' });
    const drawn = within(screen.getByRole('table')).getAllByRole('cell').map((c) => c.textContent);
    // The first column heads its row.
    expect(screen.getByRole('table').textContent).toMatch(/May 4, 2026, 5:30/);
    expect(drawn.slice(-2)).toEqual(['3 May 2026', '2026-13-45, 2026-05-03']);
  });

  it('shows a source\u2019s word as it is, also one written like a key of ours', () => {
    const cells = { status: '$t(dashboards.page.denied)', priority: '{{x}}' };
    show({ value: 1, total: 1, rows: [row('r1', { cells })] }, { definition: { type: 'table', columns: ['title', 'status', 'priority'] } });
    expect(screen.getByRole('table').textContent).toContain('$t(dashboards.page.denied)');
    expect(screen.getByRole('table').textContent).toContain('{{x}}');
  });

  it('never links to a script or to nothing', () => {
    show({ value: 2, total: 2, rows: [row('r1', { url: 'javascript:alert(1)' }), row('r2', { url: null, title: null })] }, { definition });
    expect(screen.queryByRole('link')).toBeNull();
    expect(screen.getByText('Without a name')).toBeTruthy();
  });

  it('at least: some of them, in no promised order, and no exact total', () => {
    show({ status: 'partial', reason: 'at_least', value: 30, total: 30, rows: [row('r1')] }, { definition });
    expect(screen.getByText('These are some of them, in no particular order.')).toBeTruthy();
    expect(screen.getByText('1 of ≥ 30')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Show more' })).toBeNull();
  });

  it('nothing matches is good news, not an empty table', () => {
    show({ value: 0, total: 0, rows: [] }, { definition });
    expect(screen.getByText('Nothing matches.')).toBeTruthy();
    expect(screen.queryByRole('table')).toBeNull();
  });
});

async function choose(action: string) {
  const trigger = screen.getByRole('button', { name: 'Options for Past due' });
  trigger.focus();
  fireEvent.keyDown(trigger, { key: 'Enter' });
  fireEvent.click(within(await screen.findByRole('menu')).getByRole('menuitem', { name: (name) => name.endsWith(action) }));
}

const cellsOf = (table: HTMLElement) =>
  within(table).getAllByRole('row').slice(1).map((r) => [...r.querySelectorAll('th,td')].map((c) => c.textContent));

describe('every tile with a number has a table view', () => {
  const GROUPS = [
    { key: 'DONE', label: 'DONE', count: 4 },
    { key: 'IN_PROGRESS', label: 'IN_PROGRESS', count: 3 },
  ];

  it('bar', async () => {
    show({ value: 9, total: 9, groups: GROUPS, otherGroups: 5, ungrouped: 2, groupsCapped: true }, { definition: { type: 'bar', group_by: { field: 'status' } } });
    // More groups than were looked at: also what is read aloud claims no largest one.
    expect(screen.getByRole('img', { name: 'Past due. Very many groups were found, so these may not be the largest.' })).toBeTruthy();
    expect(screen.getByText('More groups, not shown: 5')).toBeTruthy();
    expect(screen.getByText('In no group: 2')).toBeTruthy();
    expect(screen.getByText('Very many groups were found, so these may not be the largest.')).toBeTruthy();
    await choose('View as table');
    expect(cellsOf(screen.getByRole('table', { name: 'Past due' }))).toEqual([['Done', '4'], ['In progress', '3']]);
    await choose('View as chart');
    expect(screen.queryByRole('table')).toBeNull();
  });

  it('bar, all groups looked at: names the largest', () => {
    show({ value: 7, total: 7, groups: GROUPS, otherGroups: 0 }, { definition: { type: 'bar', group_by: { field: 'status' } } });
    expect(screen.getByRole('img', { name: 'Past due. Bar chart. Largest: Done, 4.' })).toBeTruthy();
  });

  it('bar, at least: every number is marked, and no claim about the largest or the others', async () => {
    show({ status: 'partial', reason: 'at_least', value: 7, total: 7, groups: GROUPS }, { definition: { type: 'bar', group_by: { field: 'status' } } });
    const chart = screen.getByRole('img');
    expect(chart.getAttribute('aria-label')).not.toContain('Largest');
    expect(chart.textContent).toContain('≥ 4');
    expect(screen.getByText('There may be more groups.')).toBeTruthy();
    await choose('View as table');
    expect(cellsOf(screen.getByRole('table'))).toEqual([['Done', '≥ 4'], ['In progress', '≥ 3']]);
  });

  it('line, with what is older than the first month', async () => {
    const groups = [
      { key: '2026-06', label: '2026-06', count: 0 },
      { key: '2026-07', label: '2026-07', count: 1200 },
      { key: '2026-08', label: '2026-08', count: 2 },
    ];
    show({ value: 1202, total: 1210, groups, olderRecords: 8 }, { definition: { type: 'line', group_by: { month: 'created' } } });
    expect(screen.getByRole('img', { name: 'Past due. Line chart, Jun 2026 to Aug 2026. Latest: 2. Highest: 1,200 in Jul 2026.' })).toBeTruthy();
    expect(screen.getByText('In earlier months: 8')).toBeTruthy();
    await choose('View as table');
    expect(cellsOf(screen.getByRole('table'))).toEqual([['Jun 2026', '0'], ['Jul 2026', '1,200'], ['Aug 2026', '2']]);
  });

  it('line, at least: every number is marked, and no claim about the highest month', () => {
    const groups = [{ key: '2026-07', label: '2026-07', count: 4 }, { key: '2026-08', label: '2026-08', count: 3 }];
    show({ status: 'partial', reason: 'at_least', value: 7, total: 7, groups }, { definition: { type: 'line', group_by: { month: 'created' } } });
    expect(screen.getByRole('img', { name: 'Past due. Line chart, Jul 2026 to Aug 2026. Latest: ≥ 3.' })).toBeTruthy();
  });

  it('number, and what it counts on request', async () => {
    show({ value: 6, total: 7, withoutNumber: 4 }, { definition: { measure: { op: 'sum', field: 'points' } } });
    await choose('View as table');
    expect(cellsOf(screen.getByRole('table'))).toEqual([['Sum: Points', '6'], ['Records', '7']]);
    expect(screen.queryByText(/The number of records in/)).toBeNull();
    await choose('What this counts');
    expect(screen.getByText(/The number of records in/)).toBeTruthy();
  });
});
