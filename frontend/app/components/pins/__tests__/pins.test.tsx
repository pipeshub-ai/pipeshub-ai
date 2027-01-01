import React from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { getI18n } from 'react-i18next';
import { installMemoryStorage } from '@/lib/api/__tests__/sse-response';
import type { PinnedItem, PinnedItems } from '../api';

installMemoryStorage();

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => '/chat/',
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
const api = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), delete: vi.fn() }));
vi.mock('@/lib/api', async (original) => ({ ...(await original<object>()), apiClient: api }));
const toastApiFailure = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api/error-toast', () => ({ toastApiFailure }));

const { useFeatureFlagsStore } = await import('@/lib/store/feature-flags-store');
const { clearSessionCache } = await import('@/lib/api/session-cache');
const { PinButton, PinnedGroup } = await import('..');
const { usePinsStore } = await import('../store');
const { PinnedItemsSection, RAIL_PINNED_ITEMS } = await import('@/app/(main)/chat/sidebar/pinned-items-section');
const { ArtifactActionMenu } = await import('@/app/(main)/artifacts/components/artifact-actions');

const pin = (n: number, extra: Partial<PinnedItem> = {}): PinnedItem => ({
  kind: n % 2 ? 'dashboard' : 'artifact',
  id: `id-${n}`,
  title: `Item ${n}`,
  pinnedAt: new Date(Date.UTC(2026, 4, 1, 12, 0, 60 - n)).toISOString(),
  ...extra,
});
const shownIds = () => usePinsStore.getState().items?.map((item) => item.id);
const pins = (n: number) => Array.from({ length: n }, (_, i) => pin(i + 1));
const answers = (list: PinnedItems) => api.get.mockResolvedValue({ data: list });
const flag = (on: boolean) => useFeatureFlagsStore.setState({ flags: { ENABLE_DASHBOARDS: on } as never });
const show = (node: React.ReactNode) => render(<Theme>{node}</Theme>);
const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });
const links = () => screen.queryAllByRole('link').map((a) => [a.textContent, a.getAttribute('href')?.replace('/?', '?')]);
/** What a store of the browser keeps, key and value. */
const stored = (kept: Storage) => Array.from({ length: kept.length }, (_, i) => kept.key(i) ?? '').map((key) => [key, kept.getItem(key)] as const);
const refusal = { statusCode: 404, message: 'There is nothing here that you can pin' };

beforeAll(() => {
  globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} } as never;
  Element.prototype.scrollIntoView ??= () => {};
});
beforeEach(() => {
  flag(true);
  answers({ items: [], incomplete: false });
  api.put.mockImplementation(async (url: string) => {
    const [, kind, id] = /pins\/(\w+)\/(.+)$/.exec(url)!;
    return { data: { kind, id, title: `${id} as the server names it`, pinnedAt: '2026-06-01T00:00:00.000Z' } };
  });
  api.delete.mockResolvedValue({});
});
afterEach(() => {
  cleanup();
  clearSessionCache();
  vi.clearAllMocks();
  window.localStorage.clear();
  window.sessionStorage.clear();
});

describe('pins while dashboards are off, or not known to be on', () => {
  it.each([['off', { ENABLE_DASHBOARDS: false }], ['not loaded', null]])('%s: nothing is offered, shown or asked for', async (_name, flags) => {
    useFeatureFlagsStore.setState({ flags: flags as never });
    show(<><PinButton item={pin(1)} /><PinnedGroup /><PinnedItemsSection /></>);
    await settle();
    expect(screen.queryAllByRole('button')).toHaveLength(0);
    expect(screen.queryByText('Pinned files and dashboards')).toBeNull();
    expect(api.get).not.toHaveBeenCalled();
  });
});

describe('the pin of a page', () => {
  it('says what a press does, by name, and shows it at once', async () => {
    let made: (value: unknown) => void = () => undefined;
    api.put.mockReturnValue(new Promise((resolve) => { made = resolve; }));
    show(<PinButton item={{ kind: 'dashboard', id: 'd 1', title: 'Overdue' }} />);
    const button = screen.getByRole('button', { name: 'Pin Overdue' }) as HTMLButtonElement;
    expect(button.disabled, 'in its place, but not to be pressed before it is known').toBe(true);
    await waitFor(() => expect(button.disabled).toBe(false));
    fireEvent.click(button);
    expect(screen.getByRole('button', { name: 'Unpin Overdue' })).toBe(button);
    expect(api.put).toHaveBeenCalledWith('/api/v1/pins/dashboard/d%201');
    await act(async () => made({ data: { kind: 'dashboard', id: 'd 1', title: 'Overdue', pinnedAt: '2026-06-01T00:00:00.000Z' } }));
    fireEvent.click(button);
    expect(api.delete).toHaveBeenCalledWith('/api/v1/pins/dashboard/d%201');
    expect(screen.getByRole('button', { name: 'Pin Overdue' })).toBe(button);
    await settle();
  });

  it('goes back when the server refuses, and says why', async () => {
    api.put.mockRejectedValue(refusal);
    show(<PinButton item={{ kind: 'dashboard', id: 'd1', title: 'Overdue' }} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Pin Overdue' }));
    await screen.findByRole('button', { name: 'Pin Overdue' });
    expect(toastApiFailure).toHaveBeenCalledWith(refusal, "Couldn't pin this");
  });

  it('a refused unpin puts the item back in its place', async () => {
    answers({ items: pins(3), incomplete: false });
    api.delete.mockRejectedValue({ statusCode: 503 });
    show(<PinnedGroup />);
    fireEvent.click(await screen.findByRole('button', { name: 'Unpin Item 2' }));
    expect(screen.queryByText('Item 2')).toBeNull();
    await waitFor(() => expect(links().map(([text]) => text?.slice(0, 6))).toEqual(['Item 1', 'Item 2', 'Item 3']));
    expect(toastApiFailure).toHaveBeenCalledWith({ statusCode: 503 }, "Couldn't unpin this");
  });

  it('a list asked for before a change does not undo it when it arrives', async () => {
    show(<PinButton item={{ kind: 'artifact', id: 'f1', title: 'Chart' }} />);
    const button = await screen.findByRole('button', { name: 'Pin Chart' });
    let late: (value: unknown) => void = () => undefined;
    api.get.mockReturnValue(new Promise((resolve) => { late = resolve; }));
    act(() => void usePinsStore.getState().load());
    fireEvent.click(button);
    await settle();
    const asked = api.get.mock.calls.length;
    answers({ items: [pin(3), { ...pin(2), id: 'f1', title: 'Chart' }], incomplete: false });
    await act(async () => late({ data: { items: [], incomplete: false } }));
    expect(screen.getByRole('button', { name: 'Unpin Chart' })).toBeTruthy();
    // and another is asked for, which knows of it, and of what else there is
    expect(api.get.mock.calls.length).toBe(asked + 1);
    expect(shownIds()).toEqual(['id-3', 'f1']);
  });

  it('a list that arrives while a change is on its way does not undo it, and another is asked for when it is through', async () => {
    const chart: PinnedItem = { ...pin(2), id: 'f1', title: 'Chart' };
    show(<PinButton item={chart} />);
    let through: (value: unknown) => void = () => undefined;
    api.put.mockReturnValue(new Promise((resolve) => { through = resolve; }));
    fireEvent.click(await screen.findByRole('button', { name: 'Pin Chart' }));
    await act(async () => usePinsStore.getState().load());
    expect(shownIds()).toEqual(['f1']);
    const asked = api.get.mock.calls.length;
    answers({ items: [chart, pin(3)], incomplete: false });
    await act(async () => through({ data: chart }));
    await settle();
    expect(api.get.mock.calls.length).toBe(asked + 1);
    expect(shownIds()).toEqual(['f1', 'id-3']);
  });

  it('when the list that is asked for again fails, the next try is the person\'s', async () => {
    const chart: PinnedItem = { ...pin(2), id: 'f1', title: 'Chart' };
    show(<PinButton item={chart} />);
    let through: (value: unknown) => void = () => undefined;
    api.put.mockReturnValue(new Promise((resolve) => { through = resolve; }));
    fireEvent.click(await screen.findByRole('button', { name: 'Pin Chart' }));
    await act(async () => usePinsStore.getState().load());
    const asked = api.get.mock.calls.length;
    // Six failures, then an answer, so that a store that asks without an end still ends here.
    for (let i = 0; i < 6; i += 1) api.get.mockRejectedValueOnce(new Error('offline'));
    await act(async () => through({ data: chart }));
    await settle();
    expect(api.get.mock.calls.length).toBe(asked + 1);
    expect(usePinsStore.getState().failed).toBe(true);
    expect(shownIds()).toEqual(['f1']);
    api.get.mockReset();
    answers({ items: [chart, pin(3)], incomplete: false });
    await act(async () => usePinsStore.getState().load());
    expect(usePinsStore.getState().failed).toBe(false);
    expect(shownIds()).toEqual(['f1', 'id-3']);
  });

  it('two changes of one item reach the server one after the other, and the last one holds', async () => {
    const chart: PinnedItem = { ...pin(2), id: 'f1', title: 'Chart' };
    show(<PinButton item={chart} />);
    let through: (value: unknown) => void = () => undefined;
    api.put.mockReturnValue(new Promise((resolve) => { through = resolve; }));
    fireEvent.click(await screen.findByRole('button', { name: 'Pin Chart' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Unpin Chart' }));
    await settle();
    expect(shownIds()).toEqual([]);
    expect(api.delete).not.toHaveBeenCalled();
    await act(async () => through({ data: chart }));
    await settle();
    expect(api.delete).toHaveBeenCalledTimes(1);
    expect(shownIds()).toEqual([]);
  });

  it('when the last of several changes is refused, what the server has shows again', async () => {
    const chart: PinnedItem = { ...pin(2), id: 'f1', title: 'Chart' };
    show(<PinButton item={chart} />);
    api.put.mockResolvedValue({ data: chart });
    api.delete.mockRejectedValue({ statusCode: 503 });
    fireEvent.click(await screen.findByRole('button', { name: 'Pin Chart' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Unpin Chart' }));
    await settle();
    expect(usePinsStore.getState().items).toEqual([chart]);
  });

  it('a refused unpin does not bring back a file that was deleted meanwhile', async () => {
    answers({ items: pins(3), incomplete: false });
    let refuse: (error: unknown) => void = () => undefined;
    api.delete.mockReturnValue(new Promise((_, reject) => { refuse = reject; }));
    show(<PinnedGroup />);
    fireEvent.click(await screen.findByRole('button', { name: 'Unpin Item 2' }));
    act(() => usePinsStore.getState().forget({ kind: 'artifact', id: 'id-2' }));
    await act(async () => refuse({ statusCode: 503 }));
    await settle();
    expect(shownIds()).toEqual(['id-1', 'id-3']);
  });

  it('a list that came during a change is asked for once more, when the change is through', async () => {
    answers({ items: pins(2), incomplete: false });
    show(<PinnedGroup />);
    await screen.findByText('Item 2');
    let late: (value: unknown) => void = () => undefined;
    let through: (value: unknown) => void = () => undefined;
    api.get.mockReturnValueOnce(new Promise((resolve) => { late = resolve; }));
    api.delete.mockReturnValue(new Promise((resolve) => { through = resolve; }));
    act(() => void usePinsStore.getState().load());
    fireEvent.click(screen.getByRole('button', { name: 'Unpin Item 1' }));
    // Somebody closed the second one meanwhile.
    answers({ items: [], incomplete: false });
    await act(async () => late({ data: { items: [pin(1)], incomplete: false } }));
    await settle();
    expect(links().map(([text]) => text?.slice(0, 6)), 'not shown, and not asked again yet').toEqual(['Item 2']);
    expect(api.get).toHaveBeenCalledTimes(2);
    await act(async () => through({}));
    await waitFor(() => expect(screen.queryByText('Item 2')).toBeNull());
    await settle();
    expect(api.get).toHaveBeenCalledTimes(3);
  });
});

describe('the group in All artifacts', () => {
  it('shows every pin in the order of the answer, each a link to its page', async () => {
    answers({ items: [pin(1), pin(2, { title: 'chart.png', mimeType: 'image/png' })], incomplete: false });
    show(<PinnedGroup />);
    const group = await screen.findByRole('region', { name: 'Pinned files and dashboards' });
    expect(within(group).getAllByRole('listitem')).toHaveLength(2);
    expect(links()).toEqual([['Item 1Dashboard', '/dashboards?dashboardId=id-1'], ['chart.pngFile', '/artifacts?artifactId=id-2']]);
  });

  it('is not there without a pin, and says it when something could not be read', async () => {
    show(<PinnedGroup />);
    await settle();
    expect(screen.queryByRole('region')).toBeNull();
    cleanup();
    answers({ items: [pin(1)], incomplete: true });
    show(<PinnedGroup />);
    expect((await screen.findByRole('status')).textContent).toContain('Some pinned items could not be loaded. They are still pinned.');
    expect(links()).toHaveLength(1);
  });

  it('after a failure says so and tries again, without a toast', async () => {
    api.get.mockRejectedValueOnce({ statusCode: 503 });
    show(<PinnedGroup />);
    expect((await screen.findByRole('status')).textContent).toContain("Couldn't load your pinned items");
    expect(api.get).toHaveBeenCalledWith('/api/v1/pins', { suppressErrorToast: true });
    answers({ items: [pin(1)], incomplete: false });
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await screen.findByRole('link');
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('keeps the keyboard in the list when a row is unpinned', async () => {
    answers({ items: pins(3), incomplete: false });
    show(<PinnedGroup />);
    for (const [press, next] of [['Unpin Item 2', 'Unpin Item 3'], ['Unpin Item 3', 'Unpin Item 1']]) {
      const button = await screen.findByRole('button', { name: press });
      button.focus();
      fireEvent.click(button);
      await settle();
      expect(document.activeElement?.getAttribute('aria-label')).toBe(next);
    }
  });

  it('hands the keyboard to the page when the last row is unpinned, and only then', async () => {
    answers({ items: pins(2), incomplete: false });
    const emptied = vi.fn();
    show(<PinnedGroup onEmptied={emptied} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Unpin Item 1' }));
    await settle();
    expect(emptied).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole('button', { name: 'Unpin Item 2' }));
    await settle();
    expect(emptied).toHaveBeenCalledTimes(1);
  });

  it('a file that was deleted while the first list was on its way is not in it, and the others are', async () => {
    let answer: (list: { data: PinnedItems }) => void = () => {};
    api.get.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    show(<PinnedGroup />);
    act(() => usePinsStore.getState().forget({ kind: 'artifact', id: 'id-2' }));
    answer({ data: { items: pins(3), incomplete: false } });
    await screen.findByText('Item 1');
    expect(screen.queryByText('Item 2')).toBeNull();
    expect(links()).toHaveLength(2);
  });

  it('a file that was deleted here is off the list at once, and a list asked for before does not bring it back', async () => {
    answers({ items: pins(3), incomplete: false });
    show(<PinnedGroup />);
    await screen.findByText('Item 2');
    let answer: (list: { data: PinnedItems }) => void = () => {};
    api.get.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    act(() => void usePinsStore.getState().load());
    act(() => usePinsStore.getState().forget({ kind: 'artifact', id: 'id-2' }));
    expect(screen.queryByText('Item 2')).toBeNull();
    answer({ data: { items: pins(3), incomplete: false } });
    await settle();
    expect(screen.queryByText('Item 2')).toBeNull();
    expect(links()).toHaveLength(2);
    expect(api.delete).not.toHaveBeenCalled();
  });
});

describe('the group in the chat rail', () => {
  it(`shows ${RAIL_PINNED_ITEMS} at most, then See all`, async () => {
    answers({ items: pins(RAIL_PINNED_ITEMS), incomplete: false });
    show(<PinnedItemsSection />);
    await screen.findByRole('group', { name: 'Pinned files and dashboards' });
    expect(links().map(([text]) => text)).toEqual(pins(RAIL_PINNED_ITEMS).map((p) => p.title));
    act(() => usePinsStore.setState({ items: pins(RAIL_PINNED_ITEMS + 1) }));
    expect(links()).toHaveLength(RAIL_PINNED_ITEMS + 1);
    expect(links().at(-1)).toEqual(['See all', expect.stringMatching(/^\/artifacts\/?$/)]);
  });

  it('is absent without a pin and after a failure', async () => {
    show(<PinnedItemsSection />);
    await settle();
    expect(screen.queryByRole('group')).toBeNull();
    cleanup();
    clearSessionCache();
    flag(true);
    api.get.mockRejectedValue({ statusCode: 503 });
    show(<PinnedItemsSection />);
    await settle();
    expect(screen.queryByRole('group')).toBeNull();
    expect(toastApiFailure).not.toHaveBeenCalled();
  });

  it('keeps the room it took last time until the first answer, and none on a first visit', async () => {
    answers({ items: pins(2), incomplete: false });
    show(<PinnedItemsSection />);
    expect(document.querySelector('[data-pinned-room]')).toBeNull();
    await screen.findAllByRole('link');
    cleanup();
    act(() => usePinsStore.setState(usePinsStore.getInitialState(), true));
    show(<PinnedItemsSection />);
    const room = document.querySelector<HTMLElement>('[data-pinned-room]');
    expect(room).not.toBeNull();
    await screen.findAllByRole('link');
    expect(document.querySelector('[data-pinned-room]')).toBeNull();
    // a number, never a title
    expect(stored(window.sessionStorage).some(([key]) => key.endsWith('.pinnedRows'))).toBe(true);
    expect(JSON.stringify(stored(window.sessionStorage))).not.toContain('Item 1');
    // nor anything that outlives the tab: a session can end while the browser is closed
    expect(stored(window.localStorage).filter(([key]) => key.includes('inned'))).toEqual([]);
  });

  it('one answer serves every place, and a change in one shows in all', async () => {
    answers({ items: [pin(1)], incomplete: false });
    show(<><PinnedItemsSection /><PinnedGroup /><PinButton item={{ kind: 'artifact', id: 'f9', title: 'New.pdf' }} /></>);
    fireEvent.click(await screen.findByRole('button', { name: 'Pin New.pdf' }));
    expect(api.get).toHaveBeenCalledTimes(1);
    expect(links().filter(([, href]) => href === '/artifacts?artifactId=f9')).toHaveLength(2);
    await settle();
  });
});

describe("a file's menu", () => {
  const file = { artifactId: 'f1', name: 'report.csv', artifactType: 'DATA_FILE', version: 1 };
  const handlers = { onPreview: vi.fn(), onDownload: vi.fn(), onOpenChat: vi.fn(), onShare: vi.fn(), onDelete: vi.fn() };
  const open = async () => {
    const trigger = screen.getByRole('button', { name: /report\.csv/ });
    await act(async () => {
      trigger.focus();
      trigger.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    });
    return entries();
  };
  const entries = () => within(screen.getByRole('menu')).getAllByRole('menuitem').map((el) => el.textContent?.trim());
  const menu = () => show(<ArtifactActionMenu item={file} handlers={handlers} t={getI18n().t as never} />);

  it('pins the file, or unpins it, once the pins are known', async () => {
    menu();
    const before = await open();
    expect(before.some((text) => text?.endsWith('Pin'))).toBe(true);
    fireEvent.click(screen.getByRole('menuitem', { name: /Pin$/ }));
    expect(api.put, 'nobody knows yet whether it is pinned').not.toHaveBeenCalled();
    act(() => usePinsStore.setState({ items: [] }));
    expect(entries(), 'every entry where it was').toEqual(before);
    fireEvent.click(screen.getByRole('menuitem', { name: /Pin$/ }));
    await settle();
    expect(api.put).toHaveBeenCalledWith('/api/v1/pins/artifact/f1');
    cleanup();
    menu();
    expect((await open()).some((text) => text?.endsWith('Unpin'))).toBe(true);
  });

  it('does not move what is under the pointer when dashboards turn out to be on', async () => {
    useFeatureFlagsStore.setState({ flags: null });
    menu();
    const before = await open();
    expect(before.join()).not.toContain('Pin');
    act(() => flag(true));
    expect(entries()).toEqual(before);
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' });
    expect((await open()).some((text) => text?.endsWith('Pin')), 'there the next time').toBe(true);
  });

  it('nor when they turn out to be off: the entry stays, and can’t be pressed', async () => {
    usePinsStore.setState({ items: [] });
    menu();
    const before = await open();
    const entry = () => screen.getByRole('menuitem', { name: /Pin$/ });
    expect(entry().getAttribute('aria-disabled')).not.toBe('true');
    act(() => flag(false));
    expect(entries()).toEqual(before);
    expect(entry().getAttribute('aria-disabled')).toBe('true');
    fireEvent.click(entry());
    await settle();
    expect(api.put).not.toHaveBeenCalled();
    act(() => flag(true));
    expect(entry().getAttribute('aria-disabled'), 'on again while the menu is open').not.toBe('true');
    act(() => flag(false));
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' });
    expect((await open()).join(), 'gone the next time').not.toContain('Pin');
  });
});

describe('the end of a session', () => {
  it('a change of the first person that is still on its way holds nothing up for the next', async () => {
    const press = async (name: string) => fireEvent.click(await screen.findByRole('button', { name }));
    api.put.mockReturnValue(new Promise(() => undefined));
    show(<PinButton item={{ kind: 'dashboard', id: 'd1', title: 'Overdue' }} />);
    await press('Pin Overdue');
    act(() => clearSessionCache({ refetch: true }));
    act(() => flag(true));
    await press('Pin Overdue');
    expect(api.put).toHaveBeenCalledTimes(2);
  });

  it('leaves nothing about pins in the browser, not even that there were any', async () => {
    window.sessionStorage.setItem('pipeshub.rail.somebody-else.pinnedRows', '{"v":3,"at":1}');
    window.localStorage.setItem('pipeshub.rail.somebody-else.projects', '{"v":1,"at":1}');
    answers({ items: pins(2), incomplete: false });
    show(<PinnedItemsSection />);
    await screen.findAllByRole('link');
    const kept = () => stored(window.sessionStorage).filter(([key]) => key.endsWith('.pinnedRows'));
    expect(kept()).toHaveLength(2);
    act(() => clearSessionCache());
    expect(kept()).toEqual([]);
    expect(window.localStorage.getItem('pipeshub.rail.somebody-else.projects')).not.toBeNull();
  });

  it("drops one person's pins, and the next person's list does not wait for the old answer", async () => {
    answers({ items: [pin(1, { title: 'Secret plan' })], incomplete: false });
    show(<PinnedGroup />);
    await screen.findByText('Secret plan');
    api.get.mockReturnValue(new Promise(() => undefined));
    act(() => void usePinsStore.getState().load());
    answers({ items: [pin(2, { title: 'Of the next one' })], incomplete: false });
    act(() => clearSessionCache({ refetch: true }));
    expect(screen.queryByText('Secret plan')).toBeNull();
    act(() => flag(true));
    await screen.findByText('Of the next one');
  });
});
