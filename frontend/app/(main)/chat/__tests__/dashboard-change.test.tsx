import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { clearSessionCache } from '@/lib/api/session-cache';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { DashboardCards } from '../components/message-area/dashboard-card';
import { changedIn, dashboardSuggestions } from '../dashboard-suggestions';
import { useChatStore } from '../store';
import type { MessagePart } from '../types';

const api = vi.hoisted(() => ({ preview: vi.fn(), previewResults: vi.fn(), create: vi.fn(), open: vi.fn(), save: vi.fn() }));
vi.mock('@/app/(main)/dashboards/api', () => ({ DashboardsApi: api }));

// jsdom draws nothing: what asks whether an element is on screen would hold every one for hidden.
Element.prototype.getClientRects = () => [{}] as unknown as DOMRectList;
Object.defineProperty(window, 'matchMedia', {
  configurable: true, writable: true,
  value: (query: string) => ({ matches: false, media: query, addEventListener: () => {}, removeEventListener: () => {} }),
});

const base = { schemaVersion: 1, timezone: 'viewer', refreshSeconds: 60, queries: { late: { where: [{ field: 'due', to: 'today-1d' }] } } };
const LATE = { id: 't1', type: 'number', title: 'Late', width: 'third', query: 'late' };
const NEW = { type: 'number', title: 'Still open', width: 'half', query: 'late' };
const NOW = { ...base, title: 'Payments', tiles: [LATE] };
const NEXT = { ...base, title: 'Payments', tiles: [{ ...LATE, title: 'Past due' }, NEW] };
const PART: MessagePart = { type: 'dashboard_proposal', proposalId: 'dpr_1', definition: NEXT, dashboardId: 'd-1', baseVersion: 3 };
const saidOf = (tile: string | number) => ({ tile, status: 'ok', namesNothingYouCanOpen: false, sentence: [{ text: 'The number of records past due', kind: 'plain' }] });
const own = (over: object = {}) => ({
  id: 'd-1', version: 3, shareRevision: 5, relation: 'owner', withheld: null, definition: NOW, description: { tiles: [saidOf('t1')], requests: [{ tiles: ['t1'], keyed: false }] }, ...over,
});
const failure = (statusCode: number, reasonCode?: string, details?: object) => ({ message: 'secret Payments', statusCode, reasonCode, details });
const readersSee = (shareRevision: number, sentence: object[] | undefined = saidOf('t1').sentence) =>
  failure(409, 'readers_see_changes', { readers: 2, shareRevision, changes: [{ tile: 't1', parts: ['title'], title: 'Past due', sentence }] });

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });
const press = async (name: string) => { fireEvent.click(screen.getByRole('button', { name })); await settle(); };
const BUSY = 'Many numbers were just counted for you. The next ones can take up to a minute.';
const saveButton = () => screen.queryByRole('button', { name: 'Save changes' });
async function show(over: Partial<Parameters<typeof DashboardCards>[0]> = {}, part = PART) {
  render(<Theme><DashboardCards parts={[part]} own latest writing={false} conversationId="c-1" messageId="m-1" {...over} /></Theme>);
  await settle();
}

beforeEach(() => {
  useFeatureFlagsStore.setState({ flags: { ENABLE_DASHBOARDS: true }, readFailed: false });
  api.preview.mockResolvedValue({ tiles: [saidOf('t1'), saidOf(1)], requests: [{ tiles: ['t1', 1], keyed: false }] });
  api.previewResults.mockResolvedValue({ timezone: 'UTC', tiles: ['t1', 1].map((tile) => ({ tile, type: 'number', status: 'ok', reason: null, value: 4321, total: 4321 })) });
  api.create.mockResolvedValue({ dashboard: { id: 'd-7', version: 1 }, savedBefore: false });
  api.open.mockResolvedValue(own());
  api.save.mockResolvedValue(undefined);
});
afterEach(() => {
  cleanup();
  Object.values(api).forEach((mock) => mock.mockReset());
});

describe('a suggestion that changes a dashboard', () => {
  it('names the dashboard and the version it was made from, both or neither', () => {
    expect(dashboardSuggestions([PART])[0].changes).toEqual({ dashboardId: 'd-1', baseVersion: 3 });
    expect(changedIn([PART])).toBe('d-1');
    const { baseVersion: _baseVersion, ...half } = PART;
    expect(dashboardSuggestions([half])[0].changes).toBeUndefined();
    expect(changedIn([half])).toBeUndefined();
  });

  it('shows its numbers and what is different, and saves over exactly the version it was made from', async () => {
    await show();
    expect(screen.getAllByText('4,321')).toHaveLength(2);
    expect(within(screen.getByText('What changes').parentElement!).getAllByRole('listitem').map((item) => item.textContent)).toEqual([
      '"Late" is renamed "Past due"', 'New tile: "Still open"',
    ]);
    expect(screen.queryByRole('button', { name: 'Save dashboard' })).toBeNull();
    await press('Save changes');
    expect(api.save.mock.calls).toEqual([['d-1', {
      version: 3, shareRevision: 5, definition: NEXT, suggestedIn: { conversationId: 'c-1', messageId: 'm-1', proposalId: 'dpr_1' },
    }]]);
    expect(api.create).not.toHaveBeenCalled();
    expect(screen.getByRole('status').textContent).toBe('These changes are in your dashboard.');
    expect(screen.getByRole('link', { name: 'Open dashboard' }).getAttribute('href')).toContain('dashboardId=d-1');
    expect(saveButton()).toBeNull();
  });

  // The server names no dashboard when the model was not told what it says: a save over it would replace what nobody looked at.
  it.each(['neither', 'only the dashboard', 'only the version'])('with %s of the two is a new dashboard, in a chat that changes one too', async (which) => {
    const { dashboardId, baseVersion, ...rest } = PART;
    const slotId = useChatStore.getState().createSlot('c-1');
    useChatStore.getState().updateSlot(slotId, { dashboardId });
    useChatStore.setState({ activeSlotId: slotId });
    await show({}, { ...rest, ...(which === 'only the dashboard' ? { dashboardId } : which === 'only the version' ? { baseVersion } : {}) });
    expect(screen.queryByText('What changes')).toBeNull();
    expect(saveButton()).toBeNull();
    await press('Save dashboard');
    expect(api.create).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('link', { name: 'Open dashboard' }).getAttribute('href')).toContain('dashboardId=d-7');
    expect([api.save.mock.calls, api.open.mock.calls]).toEqual([[], []]);
  });

  it('is not saved while the answer is written, nor before it can be said what its tiles count', async () => {
    await show({ writing: true });
    expect(saveButton()).toBeNull();
    cleanup();
    api.preview.mockReturnValue(new Promise(() => {}));
    await show();
    expect(saveButton()).toBeNull();
  });

  it('is not saved over a dashboard while one of its tiles does not say what it counts, and says why', async () => {
    const why = 'This can be saved once every tile says what it counts.';
    const off = (tile: string | number) => ({ tile, status: 'unsupported', reason: 'switched_off' });
    const requests = [{ tiles: ['t1', 1], keyed: false }];
    for (const tiles of [[off('t1'), off(1)], [saidOf('t1'), off(1)], [saidOf('t1')]]) {
      api.preview.mockResolvedValueOnce({ tiles, requests });
      await show();
      expect(screen.getByText('What changes')).toBeTruthy();
      expect(screen.getByText(why)).toBeTruthy();
      expect(saveButton()).toBeNull();
      cleanup();
    }
    await show();
    expect(screen.queryByText(why)).toBeNull();
    expect(saveButton()).toBeTruthy();
  });

  it('kept as a new one, it needs the same words', async () => {
    api.preview.mockResolvedValue({ tiles: [saidOf('t1'), { tile: 1, status: 'unsupported', reason: 'switched_off' }], requests: [{ tiles: ['t1', 1], keyed: false }] });
    api.open.mockRejectedValue(failure(404));
    await show();
    await press('Keep it as a new dashboard');
    expect(screen.getByText('This can be saved once every tile says what it counts.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Save dashboard' })).toBeNull();
  });

  it.each(['still counting', 'refused for a minute', 'failed'])('is not saved while its numbers are not there: %s', async (how) => {
    if (how === 'still counting') api.previewResults.mockReturnValue(new Promise(() => {}));
    else if (how === 'failed') api.previewResults.mockRejectedValue(failure(500));
    else api.previewResults.mockRejectedValue({ ...failure(429), originalError: { response: { headers: { 'retry-after': '60' } } } });
    await show();
    expect(screen.getByText('What changes')).toBeTruthy();
    expect(screen.queryByText('4,321')).toBeNull();
    expect(saveButton()).toBeNull();
    expect(screen.queryByText(BUSY) !== null).toBe(how === 'refused for a minute');
  });

  it('can be saved when a tile only says that it is too slow to count, or has no number to give', async () => {
    api.previewResults.mockResolvedValue({ timezone: 'UTC', tiles: [
      { tile: 't1', type: 'number', status: 'failed', reason: 'too_slow', value: null, total: null },
      { tile: 1, type: 'number', status: 'failed', reason: 'too_broad', value: null, total: null },
    ] });
    await show();
    expect(saveButton()).toBeTruthy();
  });

  it('is saved once, however fast it is pressed', async () => {
    api.save.mockReturnValue(new Promise(() => {}));
    await show();
    const button = saveButton()!;
    fireEvent.click(button);
    fireEvent.click(button);
    await settle();
    expect(api.save).toHaveBeenCalledTimes(1);
  });

  it('that was saved in another window says that it is saved, and is not saved again', async () => {
    await show();
    api.save.mockRejectedValue(failure(409, 'version_changed'));
    api.open.mockResolvedValue(own({ version: 4, definition: { ...NEXT, tiles: [NEXT.tiles[0], { ...NEW, id: 't2' }] } }));
    await press('Save changes');
    expect(screen.getByRole('status').textContent).toBe('These changes are in your dashboard.');
    expect(saveButton()).toBeNull();
    expect(api.create).not.toHaveBeenCalled();
  });

  it('is nothing to somebody who did not ask for it', async () => {
    await show({ own: false });
    expect(document.body.textContent).not.toContain('Payments');
    expect([api.open.mock.calls, api.preview.mock.calls]).toEqual([[], []]);
  });

  it('whose words go while it is on the page keeps nothing of them, and nothing can be saved, also where it was kept as new', async () => {
    const gone = { ...PART, definition: {} } as MessagePart;
    const card = (part: MessagePart) => <Theme><DashboardCards parts={[part]} own latest writing={false} conversationId="c-1" messageId="m-1" /></Theme>;
    for (const asNew of [false, true]) {
      if (asNew) api.open.mockRejectedValue(failure(404));
      const view = render(card(PART));
      await settle();
      if (asNew) await press('Keep it as a new dashboard');
      expect(screen.getByRole('button', { name: asNew ? 'Save dashboard' : 'Save changes' })).toBeTruthy();
      view.rerender(card(gone));
      await settle();
      expect(screen.queryByRole('button')).toBeNull();
      expect(document.body.textContent).not.toMatch(/4,321|Past due|Still open|The number of records|can be saved/);
      cleanup();
    }
  });

  it('asks nothing by itself in an older answer', async () => {
    await show({ latest: false });
    expect(api.open).not.toHaveBeenCalled();
  });

  it('says that it is saved when it is, also after a reload', async () => {
    api.open.mockResolvedValue(own({ version: 4, definition: { ...NEXT, tiles: [NEXT.tiles[0], { ...NEW, id: 't2' }] } }));
    await show();
    expect(screen.getByRole('status').textContent).toBe('These changes are in your dashboard.');
    expect(saveButton()).toBeNull();
  });

  it('is never saved over what was saved since: known when the card opens, or told by the server', async () => {
    api.open.mockResolvedValue(own({ version: 4 }));
    await show();
    expect(screen.getByText(/saved again after this was suggested/)).toBeTruthy();
    expect(saveButton()).toBeNull();
    cleanup();
    api.open.mockResolvedValueOnce(own());
    api.save.mockRejectedValue(failure(409, 'version_changed'));
    await show();
    await press('Save changes');
    expect(screen.getByText(/saved again after this was suggested/)).toBeTruthy();
    expect(saveButton()).toBeNull();
    expect(api.save).toHaveBeenCalledTimes(1);
  });

  it('asks before readers see new words, and takes the yes for the readers it named', async () => {
    api.save.mockRejectedValueOnce(readersSee(6)).mockRejectedValueOnce(readersSee(7));
    await show();
    await press('Save changes');
    const dialog = screen.getByRole('alertdialog');
    expect(within(dialog).getByText('Past due')).toBeTruthy();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await settle();
    // Somebody was added meanwhile: that yes was for others, so it is asked again.
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Save' }));
    await settle();
    expect(api.save.mock.calls.map(([, { shareRevision, confirmAudience }]) => [shareRevision, confirmAudience])).toEqual([[5, undefined], [6, 6], [7, 7]]);
    expect(screen.getByRole('status').textContent).toBe('These changes are in your dashboard.');
  });

  it('takes no yes to a tile that does not say what it counts', async () => {
    api.save.mockRejectedValue(readersSee(6, []));
    await show();
    await press('Save changes');
    const dialog = screen.getByRole('alertdialog');
    expect(dialog.textContent).toContain('This can be saved once every tile says what it counts.');
    expect(within(dialog).queryByRole('button', { name: 'Save' })).toBeNull();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(document.activeElement).toBe(saveButton()));
    expect(api.save).toHaveBeenCalledTimes(1);
  });

  it('gives the keyboard back to Save changes when the question to readers is not answered with yes', async () => {
    api.save.mockRejectedValue(readersSee(6));
    await show();
    // As in a browser where a click gives a button no focus.
    (document.activeElement as HTMLElement | null)?.blur();
    await press('Save changes');
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(document.activeElement).toBe(saveButton()));
    expect(api.save).toHaveBeenCalledTimes(1);
  });

  it('of a dashboard that is gone, or somebody else’s by now, can be kept as a new one', async () => {
    api.open.mockRejectedValue(failure(404));
    await show();
    expect(saveButton()).toBeNull();
    await press('Keep it as a new dashboard');
    await press('Save dashboard');
    // The ids were the other dashboard's.
    expect(api.create.mock.calls[0][0].definition.tiles.map((tile: object) => 'id' in tile)).toEqual([false, false]);
    expect(screen.getByRole('status').textContent).toBe('Saved. Only you can see it.');
    cleanup();
    api.open.mockResolvedValue({ ...own(), relation: 'reader' });
    await show();
    expect(screen.getByRole('button', { name: 'Keep it as a new dashboard' })).toBeTruthy();
  });

  it('that turns out to be gone when it is saved can be kept as a new one', async () => {
    await show();
    api.open.mockRejectedValue(failure(404));
    api.save.mockRejectedValue(failure(404));
    await press('Save changes');
    expect(saveButton()).toBeNull();
    await press('Keep it as a new dashboard');
    await press('Save dashboard');
    expect(api.create).toHaveBeenCalledTimes(1);
  });

  it('cannot be saved when nobody can say what the dashboard counts, or its owner is not shown all of it', async () => {
    api.open.mockResolvedValue(own({ description: null }));
    await show();
    expect(screen.getByText(/can't be read just now/)).toBeTruthy();
    expect(saveButton()).toBeNull();
    cleanup();
    const { queries: _queries, ...cut } = NOW;
    api.open.mockResolvedValue(own({ withheld: 'not_visible', definition: cut }));
    await show();
    expect(screen.getByText(/names something you can't open/)).toBeTruthy();
    expect(saveButton()).toBeNull();
    cleanup();
    api.open.mockResolvedValue(own({ withheld: 'unknown', definition: cut }));
    await show();
    expect(screen.getByText(/can't be read just now/)).toBeTruthy();
    expect(saveButton()).toBeNull();
    cleanup();
    api.open.mockResolvedValue(own({ definition: { ...NOW, tiles: [{ id: 't1' }] } }));
    await show();
    expect(screen.getByText(/newer version/)).toBeTruthy();
    expect(saveButton()).toBeNull();
  });

  it.each([[503, 'could not be saved', true], [400, "can't be used any more", false]])('says a failed save in its own words (%s)', async (status, words, again) => {
    api.save.mockRejectedValue(failure(status));
    await show();
    await press('Save changes');
    expect(screen.getByRole('alert').textContent).toContain(words);
    expect(document.body.textContent).not.toContain('secret');
    expect(saveButton() !== null).toBe(again);
  });

  it('a dashboard that could not be read is read again when asked', async () => {
    api.open.mockRejectedValueOnce(failure(503));
    await show();
    expect(saveButton()).toBeNull();
    await press('Try again');
    expect(saveButton()).toBeTruthy();
  });

  it('is gone with the session', async () => {
    await show();
    act(() => clearSessionCache());
    expect(document.body.textContent).not.toContain('Still open');
    expect(saveButton()).toBeNull();
  });
});
