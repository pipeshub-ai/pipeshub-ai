import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import type { SSEEvent } from '@/lib/api';
import { clearSessionCache, onSessionEnd } from '@/lib/api/session-cache';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useToastStore } from '@/lib/store/toast-store';
import { createAGUIEventHandler } from '../agui-event-handler';
import type { StreamMessageCallbacks } from '../api';
import { DashboardCards } from '../components/message-area/dashboard-card';
import { getVisibleRootParts } from '../components/message-area/agent-activity';
import { useChatStore } from '../store';
import type { MessagePart } from '../types';

const api = vi.hoisted(() => ({ preview: vi.fn(), previewResults: vi.fn(), create: vi.fn() }));
vi.mock('@/app/(main)/dashboards/api', () => ({ DashboardsApi: api }));

Object.defineProperty(window, 'matchMedia', {
  configurable: true,
  writable: true,
  value: (query: string) => ({ matches: false, media: query, addEventListener: () => {}, removeEventListener: () => {} }),
});

const TITLE = 'Late <b>tickets</b> [x](javascript:alert(1))';
const DEFINITION = {
  schemaVersion: 1, title: TITLE, layout: 'grid', timezone: 'viewer', weekStartsOn: 'monday', refreshSeconds: 60,
  queries: { late: { where: [{ field: 'due', to: 'today-1d' }] } },
  // New tiles: they get an id when they are saved, and are told apart by their place until then.
  tiles: [
    { type: 'number', title: 'Past due', width: 'third', query: 'late' },
    { type: 'text', title: 'About', width: 'full', text: 'What is late.' },
    { type: 'table', title: 'The tickets', width: 'full', query: 'late', columns: ['title'], sort: 'due asc', rows: 1 },
  ],
};
const PROPOSAL = { proposalId: 'dpr_1', definition: DEFINITION };
const PART: MessagePart = { type: 'dashboard_proposal', ...PROPOSAL };
const sentence = (text: string) => [{ text, kind: 'plain' }];
const DESCRIPTION = {
  tiles: [
    { tile: 0, status: 'ok', namesNothingYouCanOpen: false, sentence: sentence('The number of records past due') },
    { tile: 1, status: 'ok', namesNothingYouCanOpen: false, sentence: [] },
    { tile: 2, status: 'ok', namesNothingYouCanOpen: false, sentence: sentence('The records past due') },
  ],
  requests: [{ tiles: [0, 1, 2], keyed: false }],
};
const RESULTS = {
  timezone: 'Europe/Berlin', timezoneOf: 'viewer', narrowed: false,
  tiles: [
    { tile: 0, type: 'number', status: 'ok', reason: null, value: 4321, total: 4321 },
    { tile: 2, type: 'table', status: 'ok', reason: null, value: 4321, total: 4321, nextPageMark: 'm', rows: [{ id: 'r1', title: 'Pay twice', url: '/record/r1', app: 'Jira', cells: {} }] },
  ],
};
const failure = (statusCode: number, reasonCode?: string) => ({ type: 'SERVER_ERROR', message: `secret ${TITLE}`, statusCode, reasonCode });
const made = (over = {}) => ({ dashboard: { id: 'd-7', version: 1 }, savedBefore: false, ...over });

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });
const press = async (name: string | RegExp) => { fireEvent.click(screen.getByRole('button', { name })); await settle(); };
const switchTo = (on: boolean) => useFeatureFlagsStore.setState({ flags: { ENABLE_DASHBOARDS: on }, readFailed: false });

async function show(parts: MessagePart[] | undefined, over: Partial<Parameters<typeof DashboardCards>[0]> = {}) {
  const view = render(<Theme><DashboardCards parts={parts} own latest writing={false} conversationId="c-1" messageId="m-1" {...over} /></Theme>);
  await settle();
  return view;
}

beforeEach(() => {
  switchTo(true);
  api.preview.mockResolvedValue(DESCRIPTION);
  api.previewResults.mockResolvedValue(RESULTS);
  api.create.mockResolvedValue(made());
});
afterEach(() => {
  cleanup();
  Object.values(api).forEach((mock) => mock.mockReset());
  useToastStore.setState({ toasts: [] });
});

describe('a suggestion reaches the chat', () => {
  const feed = (...values: unknown[]) => {
    const onParts = vi.fn();
    const handle = createAGUIEventHandler({ onParts } as unknown as StreamMessageCallbacks);
    for (const value of values) handle({ event: 'CUSTOM', data: { type: 'CUSTOM', name: 'dashboard_proposed', value, runId: 'run-1' } } as SSEEvent);
    return (onParts.mock.calls.at(-1)?.[0] ?? []) as MessagePart[];
  };

  it('as a part of the answer, the same live as saved, once however often it is sent', () => {
    expect(feed(PROPOSAL, PROPOSAL)).toEqual([{ ...PART, runId: 'run-1' }]);
    expect(feed(PROPOSAL, { ...PROPOSAL, proposalId: 'dpr_2' })).toHaveLength(2);
  });

  it('never as a step of the work', () => {
    expect(getVisibleRootParts([PART], false)).toEqual([]);
  });

  it('not at all when it is no suggestion', () => {
    expect(feed(null, {}, { proposalId: 'x' }, { definition: DEFINITION })).toEqual([]);
  });
});

describe('the card', () => {
  it('counts for the person looking, and says in the product’s words what each tile counts', async () => {
    await show([PART]);
    const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    expect(api.preview.mock.calls[0].slice(0, 2)).toEqual([DEFINITION, timezone]);
    // By place in the list, and nothing for the text.
    expect(api.previewResults.mock.calls.map(([body]) => body)).toEqual([{ definition: DEFINITION, timezone, tiles: [0, 2] }]);
    expect(screen.getByText('4,321')).toBeTruthy();
    expect(screen.getByText('The number of records past due')).toBeTruthy();
    expect(screen.getByText('The records past due')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Pay twice' })).toBeTruthy();
    await press('Show more');
    expect(api.previewResults.mock.calls.at(-1)![0]).toMatchObject({ tiles: [2], pageMarks: [{ tile: 2, mark: 'm' }] });
  });

  it('stands one heading below the question of its turn, and its tiles one below it', async () => {
    await show([PART]);
    // The question is an h1; a skipped level is what a screen reader's list of headings trips over.
    expect(screen.getByRole('heading', { name: TITLE }).tagName).toBe('H2');
    const tiles = screen.getAllByRole('heading').filter((h) => h.textContent !== TITLE);
    expect(tiles.length).toBeGreaterThan(0);
    expect(new Set(tiles.map((h) => h.tagName))).toEqual(new Set(['H3']));
  });

  it('draws the author’s words as text', async () => {
    const { container } = await show([PART]);
    expect(screen.getByRole('heading', { name: TITLE })).toBeTruthy();
    expect(container.querySelector('b, a[href^="javascript"]')).toBeNull();
  });

  it('of an older answer asks nothing by itself, and nothing can be saved unseen', async () => {
    await show([PART], { latest: false });
    expect(api.preview).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Save dashboard' })).toBeNull();
    await press('Show numbers');
    expect(screen.getByText('4,321')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Save dashboard' })).toBeTruthy();
  });

  it('is not there for a reader, whose answer has no such part, nor with dashboards off', async () => {
    const { container } = await show([{ type: 'text', content: 'Here you are.' }]);
    expect(container.querySelector('section')).toBeNull();
    cleanup();
    switchTo(false);
    const off = await show([PART]);
    expect(off.container.querySelector('section')).toBeNull();
    expect(api.preview).not.toHaveBeenCalled();
  });

  it('is not drawn on somebody else\u2019s answer, even if the server sent the suggestion', async () => {
    const { container } = await show([PART], { own: false });
    expect(container.textContent).toBe('');
    expect(api.preview).not.toHaveBeenCalled();
  });

  it('says that its words are gone after a record it named was deleted', async () => {
    await show([{ type: 'dashboard_proposal', proposalId: 'dpr_1', definition: {} } as MessagePart]);
    expect(screen.getByText('This suggestion was removed because something it named was deleted. Ask for it again.')).toBeTruthy();
    expect(api.preview).not.toHaveBeenCalled();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('whose words go while it is on the page keeps none of them, asks nothing more, and cannot be saved', async () => {
    const card = (part: MessagePart) => <Theme><DashboardCards parts={[part]} own latest writing={false} conversationId="c-1" messageId="m-1" /></Theme>;
    const view = render(card(PART));
    await settle();
    expect(screen.getByText('4,321')).toBeTruthy();
    view.rerender(card({ ...PART, definition: {} } as MessagePart));
    await settle();
    expect(screen.getByText('This suggestion was removed because something it named was deleted. Ask for it again.')).toBeTruthy();
    expect(screen.queryByRole('button')).toBeNull();
    expect(document.body.textContent).not.toMatch(/4,321|past due|Pay twice|can be saved/i);
    expect([api.preview, api.previewResults].map((mock) => mock.mock.calls.length)).toEqual([1, 1]);
  });

  it('that cannot be counted now can be asked again, and not be saved meanwhile', async () => {
    api.preview.mockRejectedValueOnce(failure(503));
    await show([PART]);
    expect(screen.queryByRole('button', { name: 'Save dashboard' })).toBeNull();
    await press('Try again');
    expect(screen.getByText('4,321')).toBeTruthy();
  });

  it('of a contract that changed says so and offers no save', async () => {
    api.preview.mockRejectedValue(failure(400, 'definition_refused'));
    await show([PART]);
    expect(screen.getByText("This suggestion can't be used any more. Ask for it again.")).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Save dashboard' })).toBeNull();
  });
});

describe('saving needs the server\u2019s words for what each tile counts', () => {
  const WHY = 'This can be saved once every tile says what it counts.';
  const SWITCHED_OFF = { ...DESCRIPTION, tiles: [0, 1, 2].map((tile) => ({ tile, status: 'unsupported', reason: 'switched_off' })) };
  const withTile = (tile: number, over: object) => ({ ...DESCRIPTION, tiles: DESCRIPTION.tiles.map((one) => (one.tile === tile ? { ...one, ...over } : one)) });

  it('so with counting switched off it is not offered, and the card says why until it can be read', async () => {
    api.preview.mockResolvedValueOnce(SWITCHED_OFF);
    await show([PART]);
    expect(screen.getByText(WHY)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Save dashboard' })).toBeNull();
    // Asked again, as the line invites to: the words are there now.
    await press('Refresh');
    expect(screen.getByText('The number of records past due')).toBeTruthy();
    expect(screen.queryByText(WHY)).toBeNull();
    await press('Save dashboard');
    expect(api.create).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['one tile came without them', withTile(2, { sentence: undefined })],
    ['they are empty', withTile(0, { sentence: [] })],
    ['a tile was not described at all', { ...DESCRIPTION, tiles: DESCRIPTION.tiles.slice(0, 2) }],
  ])('not when %s', async (_, description) => {
    api.preview.mockResolvedValue(description);
    await show([PART]);
    expect(screen.getByText(WHY)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Save dashboard' })).toBeNull();
  });

  it('a text counts nothing and needs none', async () => {
    api.preview.mockResolvedValue({ ...DESCRIPTION, tiles: DESCRIPTION.tiles.filter((one) => one.tile !== 1) });
    await show([PART]);
    expect(screen.queryByText(WHY)).toBeNull();
    expect(screen.getByRole('button', { name: 'Save dashboard' })).toBeTruthy();
  });
});

describe('saving', () => {
  it('is the person’s own request: what the card shows, the suggestion as repeat key, and where it stands', async () => {
    await show([PART]);
    await press('Save dashboard');
    expect(api.create.mock.calls).toEqual([
      [{ definition: DEFINITION, suggestedIn: { conversationId: 'c-1', messageId: 'm-1', proposalId: 'dpr_1' } }, 'dpr_1'],
    ]);
    expect(screen.getByText('Saved. Only you can see it.')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open dashboard' }).getAttribute('href')).toMatch(/^\/dashboards\/?\?dashboardId=d-7$/);
    expect(screen.queryByRole('button', { name: 'Save dashboard' })).toBeNull();
  });

  it('waits until the answer is written: only then can the save say where it was suggested', async () => {
    const view = await show([PART], { writing: true, messageId: undefined });
    expect(screen.getByText('4,321')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Save dashboard' })).toBeNull();
    view.rerender(<Theme><DashboardCards parts={[PART]} own latest writing={false} conversationId="c-1" messageId="m-1" /></Theme>);
    await settle();
    await press('Save dashboard');
    expect(api.create.mock.calls[0][0]).toMatchObject({ suggestedIn: { messageId: 'm-1' } });
    // The numbers were not asked for a second time.
    expect(api.preview).toHaveBeenCalledTimes(1);
  });

  it('says that it was saved before', async () => {
    api.create.mockResolvedValue(made({ savedBefore: true }));
    await show([PART]);
    await press('Save dashboard');
    expect(screen.getByText('You saved this before.')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open dashboard' })).toBeTruthy();
  });

  it('that failed says so and goes with the same key again', async () => {
    api.create.mockRejectedValueOnce(failure(500));
    await show([PART]);
    await press('Save dashboard');
    expect(screen.getByRole('alert').textContent).toBe('The dashboard could not be saved. Try again.');
    await press('Save dashboard');
    expect(api.create.mock.calls.map(([, key]) => key)).toEqual(['dpr_1', 'dpr_1']);
    expect(screen.getByText('Saved. Only you can see it.')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it.each([
    [failure(400, 'definition_refused'), "This suggestion can't be used any more. Ask for it again."],
    [failure(409, 'too_many_dashboards'), 'You have as many dashboards as one person can keep. Delete one to save another.'],
  ])('refused for a reason the person can act on', async (error, words) => {
    api.create.mockRejectedValue(error);
    await show([PART]);
    await press('Save dashboard');
    expect(screen.getByRole('alert').textContent).toBe(words);
  });

  it.each([400, 422])('refused for good (%i: a changed contract, or a key that kept another definition): offers no second try', async (status) => {
    api.create.mockRejectedValue(failure(status));
    await show([PART]);
    await press('Save dashboard');
    expect(screen.getByRole('alert').textContent).toBe("This suggestion can't be used any more. Ask for it again.");
    expect(screen.queryByRole('button', { name: 'Save dashboard' })).toBeNull();
  });

  it('sends one request for two presses', async () => {
    api.create.mockReturnValue(new Promise(() => {}));
    await show([PART]);
    await press('Save dashboard');
    fireEvent.click(screen.getByRole('button', { name: /Sav/ }));
    expect(api.create).toHaveBeenCalledTimes(1);
  });
});

describe('the numbers stay on the card', () => {
  it('no request, store, storage, toast or console line holds one', async () => {
    const said: unknown[] = [];
    for (const level of ['log', 'info', 'warn', 'error', 'debug'] as const) vi.spyOn(console, level).mockImplementation((...args) => { said.push(args); });
    await show([PART]);
    expect(screen.getByText('4,321')).toBeTruthy();
    await press('Save dashboard');
    api.previewResults.mockRejectedValue(failure(403));
    await press('Refresh');
    const elsewhere = JSON.stringify([
      Object.values(api).flatMap((mock) => mock.mock.calls), useChatStore.getState(), { ...localStorage }, { ...sessionStorage }, window.location.href,
      useToastStore.getState().toasts, said,
    ]);
    for (const number of ['4321', '4,321', 'Pay twice']) expect(elsewhere).not.toContain(number);
    expect(JSON.stringify([said, useToastStore.getState().toasts])).not.toContain('javascript');
    vi.restoreAllMocks();
  });

  it('go when access ends and at sign-out, while the page still stands', async () => {
    await show([PART]);
    api.previewResults.mockRejectedValue(failure(403));
    await press('Refresh');
    expect(document.body.textContent).not.toMatch(/4,321|Pay twice/);
    cleanup();
    api.previewResults.mockResolvedValue(RESULTS);
    await show([PART]);
    const signal: AbortSignal = api.previewResults.mock.calls.at(-1)![1];
    const keep = onSessionEnd(() => switchTo(true));
    act(() => clearSessionCache());
    keep();
    expect(signal.aborted).toBe(true);
    expect(document.body.textContent).not.toMatch(/4,321|Pay twice/);
  });

  it('are not asked for again by themselves', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    render(<Theme><DashboardCards parts={[PART]} own latest writing={false} conversationId="c-1" messageId="m-1" /></Theme>);
    await act(async () => { await vi.advanceTimersByTimeAsync(3 * 60 * 60_000); });
    expect(api.previewResults).toHaveBeenCalledTimes(1);
    vi.useRealTimers();
  });
});

describe('several suggestions of one answer', () => {
  it('each have their own card and are saved apart', async () => {
    await show([PART, { ...PART, proposalId: 'dpr_2', definition: { ...DEFINITION, title: 'Second' } } as MessagePart]);
    const second = screen.getByRole('region', { name: 'Second' });
    fireEvent.click(within(second).getByRole('button', { name: 'Save dashboard' }));
    await settle();
    expect(api.create.mock.calls.map(([, key]) => key)).toEqual(['dpr_2']);
    expect(screen.getAllByRole('button', { name: 'Save dashboard' })).toHaveLength(1);
  });
});
