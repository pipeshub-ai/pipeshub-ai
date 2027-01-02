import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { clearSessionCache } from '@/lib/api/session-cache';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useToastStore } from '@/lib/store/toast-store';
import type { DashboardReport, ReportTile } from '../report';

const search = vi.hoisted(() => ({ params: new URLSearchParams() }));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }), usePathname: () => '/artifacts/report/', useSearchParams: () => search.params,
}));
const api = vi.hoisted(() => ({ report: vi.fn() }));
vi.mock('../../api', () => ({ ArtifactsApi: api }));

import ReportPage from '../page';

Object.defineProperty(window, 'matchMedia', {
  configurable: true, writable: true,
  value: (query: string) => ({ matches: false, media: query, addEventListener: () => {}, removeEventListener: () => {} }),
});

const TITLE = 'Zanzibar launch';
const SAYS = [{ text: 'The number of records assigned to ', kind: 'plain' as const }, { text: 'a person', kind: 'plain' as const }];

const counted = (tile: string, over: Partial<ReportTile> = {}): ReportTile =>
  ({ tile, type: 'number', status: 'ok', reason: null, title: `Tile ${tile}`, width: 'third', value: 7, total: 7, sentence: SAYS, ...over });

const byPerson = (groups: ReportTile['groups']): ReportTile =>
  counted('t2', { type: 'bar', title: 'By person', group_by: { person_role: 'assignee' }, groups, otherGroups: 0 });

const report = (over: Partial<DashboardReport> = {}): DashboardReport => ({
  id: 'a-1', own: false, title: TITLE, layout: 'grid', madeAt: Date.UTC(2026, 5, 15, 5, 30), timezone: 'Asia/Kolkata', onlyForMaker: [],
  namesUnread: false, tiles: [counted('t1')], ...over,
});

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });
const tile = (name: string) => screen.getByRole('region', { name });

async function open(given: DashboardReport | { statusCode?: number; reasonCode?: string; details?: unknown }) {
  if ('tiles' in given) api.report.mockResolvedValue(given);
  else api.report.mockRejectedValue({ type: 'SERVER_ERROR', message: `Secret of ${TITLE}`, ...given });
  render(<Theme><ReportPage /></Theme>);
  await settle();
}

/** The names of the bars, from the table that stands for the chart. */
async function bars(): Promise<string[]> {
  const trigger = screen.getByRole('button', { name: 'Options for By person' });
  act(() => trigger.focus());
  fireEvent.keyDown(trigger, { key: 'Enter' });
  await settle();
  fireEvent.click(screen.getByRole('menuitem', { name: 'View as table' }));
  await settle();
  return within(tile('By person')).getAllByRole('row').slice(1).map((row) => row.textContent ?? '');
}

beforeEach(() => {
  search.params = new URLSearchParams('artifactId=a-1');
  vi.spyOn(console, 'error').mockImplementation(() => {});
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  api.report.mockReset();
  useFeatureFlagsStore.setState(useFeatureFlagsStore.getInitialState(), true);
  useToastStore.setState({ toasts: [] });
});

describe('an open report', () => {
  it('shows the values of its moment, in the zone they were counted in, whether dashboards are on or not', async () => {
    for (const on of [false, true]) {
      useFeatureFlagsStore.setState({ flags: { ENABLE_DASHBOARDS: on }, readFailed: false });
      await open(report());
      expect(api.report).toHaveBeenLastCalledWith('a-1', expect.any(AbortSignal));
      expect(screen.getByRole('heading', { level: 1, name: TITLE })).toBeTruthy();
      expect(screen.getByText('Values as they were on June 15, 2026 at 11:00 AM (Asia/Kolkata)')).toBeTruthy();
      expect(screen.getByText('Counted from what the person who made it could open then.')).toBeTruthy();
      expect(within(tile('Tile t1')).getByText('7')).toBeTruthy();
      // What is counted always stands beside the number: on paper there is no menu to ask for it.
      expect(within(tile('Tile t1')).getByText(/The number of records assigned to/)).toBeTruthy();
      cleanup();
    }
  });

  it('a zone this browser does not know shows UTC, and says UTC', async () => {
    await open(report({ timezone: 'Mars/Olympus' }));
    expect(screen.getByText('Values as they were on June 15, 2026 at 5:30 AM (UTC)')).toBeTruthy();
  });

  it('every kind of tile', async () => {
    await open(report({
      tiles: [
        counted('sum', { measure: { op: 'sum', field: 'points' }, value: 12, total: 5, withoutNumber: 2 }),
        counted('rows', { type: 'table', columns: ['title', 'due'], rows: [{ id: 'r1', title: 'Pay', url: '/record/r1', app: 'Jira', cells: { due: '2026-06-20' } }], value: 1, total: 1 }),
        counted('bars', { type: 'bar', group_by: { field: 'priority' }, groups: [{ key: 'HIGH', label: 'HIGH', count: 7 }], otherGroups: 0 }),
        counted('line', { type: 'line', group_by: { month: 'created' }, groups: [{ key: '2026-05', label: '2026-05', count: 3 }, { key: '2026-06', label: '2026-06', count: 4 }] }),
        { tile: 'note', type: 'text', status: 'ok', reason: null, value: null, title: 'About', width: 'full', text: 'What the team still has to do.' },
        counted('none', { value: 0, total: 0 }),
        { tile: 'aside', type: null, status: 'unsupported', reason: 'newer_version', value: null },
      ],
    }));
    expect(within(tile('Tile sum')).getByText('No value for Points: 2 of 5')).toBeTruthy();
    expect(within(tile('Tile rows')).getByRole('link', { name: 'Pay' }).getAttribute('href')).toBe('/record/r1');
    expect(within(tile('Tile bars')).getByRole('img', { name: 'Tile bars. Bar chart. Largest: High, 7.' })).toBeTruthy();
    expect(within(tile('Tile line')).getByRole('img', { name: /Line chart, May 2026 to Jun 2026/ })).toBeTruthy();
    expect(within(tile('About')).getByText('What the team still has to do.')).toBeTruthy();
    expect(within(tile('Tile none')).getByText('Nothing matches.')).toBeTruthy();
    expect(within(tile('Tile')).getByText('This tile needs a newer version of PipesHub.')).toBeTruthy();
  });

  it('what could not be counted then is said so, and nothing offers to count it again', async () => {
    await open(report({
      own: true,
      onlyForMaker: [{ tile: 'slow', reason: 'too_slow' }],
      tiles: [
        counted('slow', { status: 'failed', reason: 'too_slow', value: null, total: undefined }),
        counted('away', { status: 'failed', reason: 'unavailable', value: null, total: undefined }),
        counted('broad', { status: 'failed', reason: 'too_broad', value: null, total: undefined }),
        counted('half', { status: 'partial', reason: 'unfinished', value: null, total: undefined }),
        counted('some', { status: 'partial', reason: 'at_least', value: 40, total: 40 }),
      ],
    }));
    for (const name of ['slow', 'away', 'half']) expect(within(tile(`Tile ${name}`)).getByText('This could not be counted when the report was made.')).toBeTruthy();
    expect(within(tile('Tile broad')).getByText('This covers too many records. Narrow the filter.')).toBeTruthy();
    expect(within(tile('Tile some')).getByText('At least 40')).toBeTruthy();
    expect(within(tile('Tile some')).getByText('Not every record could be counted when the report was made.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    // Its maker reads why it is theirs alone.
    expect(screen.getByText('Only you can open this report:')).toBeTruthy();
    expect(screen.getByRole('listitem').textContent).toBe('“Tile slow” was not counted completely.');
  });

  it('a table of which the report holds the first rows says on paper that it is not whole', async () => {
    const row = (i: number) => ({ id: `r${i}`, title: `Row ${i}`, url: '', app: 'Jira', cells: {} });
    await open(report({ tiles: [
      counted('cut', { type: 'table', columns: ['title'], rows: [row(1), row(2)], value: 120, total: 120 }),
      counted('whole', { type: 'table', columns: ['title'], rows: [row(3)], value: 1, total: 1 }),
    ] }));
    expect(within(tile('Tile cut')).getByText('2 of 120')).toBeTruthy();
    act(() => { window.dispatchEvent(new Event('beforeprint')); });
    expect(within(tile('Tile cut')).getByText('Only 2 of 120 rows are on this paper.')).toBeTruthy();
    expect(within(tile('Tile whole')).getByText('1 of 1')).toBeTruthy();
  });

  it('is printed by the browser', async () => {
    const print = vi.spyOn(window, 'print').mockImplementation(() => {});
    await open(report());
    fireEvent.click(screen.getByRole('button', { name: 'Print' }));
    expect(print).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('main').getAttribute('data-print')).toBe('page');
  });
});

/** What the server answers for a stored report of each version there was (`tests/unit/modules/dashboards/test_report_opened.py`). */
const STORED = join(__dirname, '../../../../../../backend/python/tests/unit/modules/dashboards/stored_reports');

describe('a report that was stored by any version', () => {
  it.each(readdirSync(STORED).filter((name) => name.endsWith('.opened.json')))('%s: every tile of it is drawn', async (name) => {
    const stored = JSON.parse(readFileSync(join(STORED, name), 'utf8')) as DashboardReport;
    await open(stored);
    expect(screen.getByRole('heading', { level: 1, name: stored.title })).toBeTruthy();
    const tiles = screen.getAllByRole('region');
    expect(tiles).toHaveLength(stored.tiles.length);
    const [number, table, byLabel, byAssignee, note, points] = tiles;
    expect(within(number).getByText('3')).toBeTruthy();
    expect(number.textContent).toContain('assignee is “Colleague” and it is inside “Container c-team”');
    expect(number.textContent).toContain('reporter is the person who made this report');
    expect(within(table).getByRole('link', { name: 'a 2' }).getAttribute('href')).toBe('/record/a-002');
    expect(within(byLabel).getByRole('img', { name: 'Open work. Bar chart. Largest: red, 3.' })).toBeTruthy();
    expect(within(byAssignee).getByRole('img', { name: 'Open work. Bar chart. Largest: Colleague, 3.' })).toBeTruthy();
    expect(note.textContent).toContain('Note');
    expect(within(points).getByText('6')).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/could not be read|could not be counted|newer version/);
  });
});

describe('the people in a report', () => {
  it('stay apart without a name, and nothing says which of them is which', async () => {
    await open(report({
      tiles: [byPerson([
        { key: 'u-1', label: null, count: 5 }, { key: 'u-2', label: 'Mei Lin', count: 4 }, { key: 'u-3', label: null, count: 3 }, { key: 'u-4', label: null, count: 2 },
      ])],
    }));
    expect(await bars()).toEqual(['A person5', 'Mei Lin4', 'Another person3', 'Another person (3)2']);
    expect(document.body.innerHTML).not.toMatch(/u-[1-4]/);
    expect(screen.queryByText('Some names could not be read.')).toBeNull();
  });

  it('a name that could not be read is no hidden one: it says so and can be asked for again', async () => {
    const unread = report({ namesUnread: true, tiles: [byPerson([{ key: 'u-1', label: null, nameUnread: true, count: 5 }])] });
    await open(unread);
    expect(screen.getByText('Some names could not be read.')).toBeTruthy();
    expect(screen.getByRole('img', { name: /Largest: Name could not be read, 5/ })).toBeTruthy();

    // Still not: what is shown stays.
    api.report.mockRejectedValue({ statusCode: 503 });
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await settle();
    expect(tile('By person')).toBeTruthy();

    api.report.mockResolvedValue(report({ tiles: [byPerson([{ key: 'u-1', label: 'Mei Lin', count: 5 }])] }));
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await settle();
    expect(screen.getByRole('img', { name: /Largest: Mei Lin, 5/ })).toBeTruthy();
    expect(screen.queryByText('Some names could not be read.')).toBeNull();
  });

  it('asked again and refused meanwhile, it is gone', async () => {
    await open(report({ namesUnread: true }));
    api.report.mockRejectedValue({ statusCode: 403, reasonCode: 'report_closed', details: { own: false, sharedBy: 'Priya', sharedAt: 5 } });
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await settle();
    expect(document.body.textContent).not.toContain(TITLE);
    expect(screen.getByText("A report you can't open")).toBeTruthy();
  });
});

describe('a report that does not open', () => {
  const closed = (details: unknown) => ({ statusCode: 403, reasonCode: 'report_closed', details });
  const why = 'Your access does not cover everything it was made from.';

  it.each([
    ['shared', closed({ own: false, sharedBy: 'Priya', sharedAt: Date.UTC(2026, 2, 3, 12) }), `Shared by Priya on 3 Mar 2026. ${why}`],
    ['shared by nobody known', closed({ own: false, sharedBy: null, sharedAt: Date.UTC(2026, 2, 3, 12) }), `Shared with you on 3 Mar 2026. ${why}`],
    ['made by the reader', closed({ own: true, sharedBy: null, sharedAt: null }), `You made it. ${why}`],
    ['without details', closed(undefined), why],
  ])('closed, %s: whose it is and since when, and no more', async (_name, given, words) => {
    await open(given);
    expect(screen.getByRole('heading', { name: "A report you can't open" })).toBeTruthy();
    const said = document.body.textContent!.replace(/Mar 3, 2026|03 Mar 2026|3 March 2026/, '3 Mar 2026');
    expect(said).toContain(words);
    expect(said).not.toContain(TITLE);
  });

  it.each([
    [{ statusCode: 404 }, 'This report is not available.', false],
    [{ statusCode: 400 }, 'This report is not available.', false],
    [{ statusCode: 409, reasonCode: 'newer_version' }, 'This report needs a newer version of PipesHub.', false],
    [{ statusCode: 503 }, "Couldn't open this report", true],
    [{ statusCode: 403 }, "Couldn't open this report", true],
    [{}, "Couldn't open this report", true],
  ])('%j: one page in our words', async (given, words, again) => {
    await open(given);
    expect(screen.getByRole('heading', { name: words })).toBeTruthy();
    expect(document.body.textContent).not.toContain(TITLE);
    expect(screen.queryByRole('button', { name: 'Try again' }) !== null).toBe(again);
    expect(useToastStore.getState().toasts).toEqual([]);
  });

  it('is left with nothing of it on the page at the end of the session', async () => {
    await open(report());
    await act(async () => { clearSessionCache(); });
    expect(document.body.textContent).not.toContain(TITLE);
    expect(document.body.textContent).not.toContain('7');
  });
});
