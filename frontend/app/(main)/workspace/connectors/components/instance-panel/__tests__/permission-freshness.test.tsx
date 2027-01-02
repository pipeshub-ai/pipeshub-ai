import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { screen, fireEvent, cleanup, within } from '@testing-library/react';
import { SWRConfig } from 'swr';
import '@/lib/__tests__/test-i18n';

const getStatus = vi.fn();
const setFilter = vi.fn();
vi.mock('../../../api', () => ({
  ConnectorsApi: {
    getPermissionStatus: (...a: unknown[]) => getStatus(...a),
    setPermissionFilter: (...a: unknown[]) => setFilter(...a),
  },
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { PermissionFreshness, PermissionFilterSetting } from '../permission-freshness';
import type { PermissionStatus } from '../../../types';
import { installDomShims, renderInTheme, makeInstance, signInAs, signOut } from '../../../__tests__/fixtures';

const status = (over: Partial<PermissionStatus> = {}): PermissionStatus => ({
  asOf: '2026-11-11T12:00:00+00:00',
  state: 'healthy',
  reachWithinMinutes: 360,
  serving: { current: true, served: true },
  lastPermissionSync: { finishedAt: '2026-11-11T11:02:09+00:00', outcome: 'succeeded' },
  pending: { roots: 0, unreadable: false, oldestChangesAgo: null },
  coverage: { records: 120, stale: 0 },
  attention: [],
  warnings: [],
  ...over,
});

function renderSetting() {
  return renderInTheme(
    <SWRConfig value={{ provider: () => new Map(), dedupingInterval: 0, focusThrottleInterval: 0 }}>
      <PermissionFilterSetting instance={makeInstance({ scope: 'team' })} />
    </SWRConfig>
  );
}

function renderCard(props: { scope?: 'team' | 'personal' } = {}) {
  const { scope = 'team' } = props;
  return renderInTheme(
    <SWRConfig value={{ provider: () => new Map(), dedupingInterval: 0 }}>
      <PermissionFreshness instance={makeInstance({ scope })} />
    </SWRConfig>
  );
}

beforeEach(() => {
  installDomShims();
  signInAs('admin');
  getStatus.mockReset().mockResolvedValue(status());
  setFilter.mockReset();
});
afterEach(() => {
  cleanup();
  signOut();
});

describe('PermissionFreshness: who sees it', () => {
  it('renders nothing, and asks nothing, for a member', () => {
    signInAs('member');
    renderCard();
    expect(screen.queryByTestId('permission-freshness')).toBeNull();
    expect(getStatus).not.toHaveBeenCalled();
  });

  it('renders nothing for a personal connector', () => {
    renderCard({ scope: 'personal' });
    expect(screen.queryByTestId('permission-freshness')).toBeNull();
    expect(getStatus).not.toHaveBeenCalled();
  });
});

describe('PermissionFreshness: only when permissions need someone', () => {
  it('renders nothing while loading, when the read fails, or when all is current', async () => {
    getStatus.mockRejectedValueOnce(new Error('boom'));
    const { unmount } = renderCard();
    await vi.waitFor(() => expect(getStatus).toHaveBeenCalledTimes(1));
    expect(screen.queryByTestId('permission-freshness')).toBeNull();
    unmount();
    renderCard();
    await vi.waitFor(() => expect(getStatus).toHaveBeenCalledTimes(2));
    expect(screen.queryByTestId('permission-freshness')).toBeNull();
  });

  it('says that the last refresh failed, and what to do', async () => {
    getStatus.mockResolvedValue(status({ state: 'failed', lastPermissionSync: { finishedAt: '2026-11-11T11:02:09+00:00', outcome: 'failed' } }));
    renderCard();
    const region = await screen.findByRole('region', { name: 'Permissions' });
    expect(region.textContent).toContain('The last permission refresh failed');
    expect(region.textContent).toContain('Choose Sync now to try again.');
  });

  it.each(['running', 'never'] as const)('a sync that is %s alone is not a notice: the card says so', async (state) => {
    getStatus.mockResolvedValue(status({ state }));
    renderCard();
    await vi.waitFor(() => expect(getStatus).toHaveBeenCalled());
    expect(screen.queryByTestId('permission-freshness')).toBeNull();
  });

  it('pending: counts the folders, in a named region', async () => {
    getStatus.mockResolvedValue(status({ state: 'pending', pending: { roots: 3, unreadable: false, oldestChangesAgo: 1 } }));
    renderCard();
    const region = await screen.findByRole('region', { name: 'Permissions' });
    expect(within(region).getByText(/3 folders are being updated/)).toBeTruthy();
    expect(within(region).queryByText(/Needs attention/)).toBeNull();
  });

  it('overflow with a failing update: says the whole connector is waiting', async () => {
    getStatus.mockResolvedValue(status({ state: 'overflow', attention: ['needs_full_pass', 'sweep_failing'] }));
    renderCard();
    await screen.findByText(/A change reached the whole connector/);
  });

  it('an unreadable waiting list says it is not known, and why in the attention list', async () => {
    getStatus.mockResolvedValue(status({ pending: { roots: 0, unreadable: true, oldestChangesAgo: null }, attention: ['pending_unreadable'] }));
    renderCard();
    await screen.findByText(/Not known: the list of folders waiting to update can't be read/);
    expect(screen.getByRole('listitem').textContent).toContain("The list of folders waiting to update can't be read.");
  });

  it.each(['healthy', 'overflow'] as const)('a rebuild that finishes on its own is not shown (%s)', async (state) => {
    getStatus.mockResolvedValue(status({ state, attention: ['needs_full_pass'] }));
    renderCard();
    await vi.waitFor(() => expect(getStatus).toHaveBeenCalled());
    await getStatus.mock.results[0].value;
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByTestId('permission-freshness')).toBeNull();
  });

  it('a rebuild that keeps failing needs attention', async () => {
    getStatus.mockResolvedValue(status({ attention: ['needs_full_pass', 'sweep_failing'] }));
    renderCard();
    expect(await screen.findByText('Needs attention (1)')).toBeTruthy();
    expect(screen.getByText(/Permission updates keep failing/)).toBeTruthy();
  });

  it('a rebuild that has not finished in a day needs attention', async () => {
    getStatus.mockResolvedValue(status({ attention: ['needs_full_pass', 'not_finishing'] }));
    renderCard();
    expect(await screen.findByText('Needs attention (1)')).toBeTruthy();
    expect(screen.getByText(/haven't finished in over a day/)).toBeTruthy();
  });

  it('words each attention code, and an unknown code generally', async () => {
    getStatus.mockResolvedValue(status({ attention: ['stale_points', 'something_new'] }));
    renderCard();
    await screen.findByText('Needs attention (2)');
    expect(screen.getByText(/found by the classic search/)).toBeTruthy();
    expect(screen.getByText("Something about this connector's permissions needs a person to look at it.")).toBeTruthy();
  });

  it("lists the connector's warnings with the fix, and collapses past five", async () => {
    const warnings = Array.from({ length: 7 }, (_, i) => ({ code: 'scheme_unreadable', items: i + 1, container: `Space ${i}`, fix: { permission: 'Browse users', vendor: 'Confluence' } }));
    getStatus.mockResolvedValue(status({ warnings }));
    renderCard();
    await screen.findByText(/1 items in Space 0 are hidden\. .* Fix: give the sync account Browse users in Confluence/);
    expect(screen.getAllByRole('listitem')).toHaveLength(5);
    fireEvent.click(screen.getByRole('button', { name: 'Show 2 more' }));
    expect(screen.getAllByRole('listitem')).toHaveLength(7);
  });

  it('says how many people could not be linked, who they are and what cures it', async () => {
    getStatus.mockResolvedValue(status({ warnings: [{ code: 'github_people_not_linked', items: 3, people: ['ann', 'bob', 'zoe'] }] }));
    renderCard();
    await screen.findByText(/^3 people in GitHub could not be linked/);
    const item = screen.getByRole('listitem').textContent;
    expect(item).toContain('GitHub names: ann, bob, zoe');
    expect(item).toMatch(/verify your company's domain .* show an email address on their GitHub profile/);
    expect(item).not.toContain('sync account');
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('names ten people, then all the server named, and never says these are all when there are more', async () => {
    const people = Array.from({ length: 12 }, (_, i) => `user-${String(i).padStart(2, '0')}`);
    getStatus.mockResolvedValue(status({ warnings: [{ code: 'github_people_not_linked', items: 40, people }] }));
    renderCard();
    await screen.findByText(/^The first 10 GitHub names: user-00, .*user-09$/);
    fireEvent.click(screen.getByRole('button', { name: 'Show 2 more' }));
    expect(screen.getByText(/^The first 12 GitHub names: .*user-11$/)).toBeTruthy();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('says that not everybody could be read, also when nobody is named', async () => {
    getStatus.mockResolvedValue(status({ warnings: [{ code: 'github_people_unread' }] }));
    renderCard();
    await screen.findByText(/^The last sync could not read all people in GitHub/);
  });

  it('names no container when the server sends none', async () => {
    getStatus.mockResolvedValue(status({ warnings: [{ code: 'scheme_unreadable', items: 4 }] }));
    renderCard();
    await screen.findByText('Some items are hidden because the sync account cannot read their permissions.');
  });
});

describe('PermissionFilterSetting: how search checks access', () => {
  const filtered = (filter: PermissionStatus['filter']) => status({ filter });

  it('shows the connector\'s mode and what its searches use, and stores a new mode', async () => {
    getStatus.mockResolvedValue(filtered({ mode: 'inherit', effective: 'legacy', blockers: [] }));
    setFilter.mockResolvedValue({ mode: 'scopes', effective: 'legacy', blockers: [] });
    renderSetting();
    const trigger = await screen.findByRole('combobox', { name: 'How search checks access' });
    expect(trigger.textContent).toBe('Deployment default');
    expect(screen.getByText(/use the classic check: results are checked after they are found\./)).toBeTruthy();

    fireEvent.click(trigger);
    fireEvent.click(await screen.findByRole('option', { name: 'Classic check' }));
    await vi.waitFor(() => expect(setFilter).toHaveBeenCalledWith('conn-1', 'legacy'));
    await vi.waitFor(() => expect(getStatus).toHaveBeenCalledTimes(2));
    expect((await screen.findByText('This change reaches search within 30 seconds.')).getAttribute('role')).toBe('status');
  });

  it('says a switch to faster search waits for up-to-date permissions, not that it reaches search within seconds', async () => {
    getStatus.mockResolvedValue(filtered({ mode: 'inherit', effective: 'legacy', blockers: [] }));
    setFilter.mockResolvedValue({ mode: 'scopes', effective: 'legacy', blockers: [] });
    renderSetting();
    fireEvent.click(await screen.findByRole('combobox', { name: 'How search checks access' }));
    fireEvent.click(await screen.findByRole('option', { name: 'Faster search' }));
    await vi.waitFor(() => expect(setFilter).toHaveBeenCalledWith('conn-1', 'scopes'));
    await vi.waitFor(() => expect(getStatus).toHaveBeenCalledTimes(2));
    const waiting = await screen.findByText(/Faster search starts once the permissions of .* are up to date\./);
    expect(waiting.getAttribute('role')).toBe('status');
    expect(screen.queryByText('This change reaches search within 30 seconds.')).toBeNull();
  });

  it('drops the waiting line once a refreshed status says faster search is in use, without a remount', async () => {
    getStatus.mockResolvedValue(filtered({ mode: 'inherit', effective: 'legacy', blockers: [] }));
    setFilter.mockResolvedValue({ mode: 'scopes', effective: 'legacy', blockers: [] });
    renderSetting();
    fireEvent.click(await screen.findByRole('combobox', { name: 'How search checks access' }));
    getStatus.mockResolvedValue(filtered({ mode: 'scopes', effective: 'legacy', blockers: [] }));
    fireEvent.click(await screen.findByRole('option', { name: 'Faster search' }));
    await screen.findByText(/Faster search starts once the permissions of .* are up to date\./);
    const calls = getStatus.mock.calls.length;
    getStatus.mockResolvedValue(filtered({ mode: 'scopes', effective: 'scopes', blockers: [] }));
    document.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('focus'));
    await vi.waitFor(() => expect(getStatus.mock.calls.length).toBeGreaterThan(calls));
    await screen.findByText(/use the faster search: results are narrowed/);
    expect(screen.queryByText(/Faster search starts once the permissions of .* are up to date\./)).toBeNull();
  });

  it('words the blockers of a refused change instead of the generic failure, and reloads the status', async () => {
    getStatus.mockResolvedValue(filtered({ mode: 'inherit', effective: 'legacy', blockers: [] }));
    setFilter.mockRejectedValue({ statusCode: 409, message: 'x', originalError: { response: { data: { error: 'not_switchable', blockers: ['store_unsupported'] } } } });
    renderSetting();
    fireEvent.click(await screen.findByRole('combobox', { name: 'How search checks access' }));
    fireEvent.click(await screen.findByRole('option', { name: 'Faster search' }));
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toBe("This deployment's vector store does not support faster search.");
    await vi.waitFor(() => expect(getStatus).toHaveBeenCalledTimes(2));
  });

  it('is hidden while faster search is blocked and not chosen, since no choice would change anything', async () => {
    getStatus.mockResolvedValue(filtered({ mode: 'inherit', effective: 'legacy', blockers: ['serving_off'] }));
    renderSetting();
    await vi.waitFor(() => expect(getStatus).toHaveBeenCalled());
    expect(screen.queryByTestId('permission-filter-setting')).toBeNull();
  });

  it('says why faster search cannot be used and offers the way back when it is chosen but blocked', async () => {
    getStatus.mockResolvedValue(filtered({ mode: 'scopes', effective: 'legacy', blockers: ['serving_off'] }));
    renderSetting();
    expect(await screen.findByText('Faster search is turned off for this deployment.')).toBeTruthy();
    fireEvent.click(screen.getByRole('combobox', { name: 'How search checks access' }));
    expect((await screen.findByRole('option', { name: 'Classic check' })).getAttribute('aria-disabled')).toBeNull();
  });

  it('renders nothing for a member', () => {
    signInAs('member');
    renderSetting();
    expect(screen.queryByTestId('permission-filter-setting')).toBeNull();
  });

  it('says faster search waits for up-to-date permissions when it is chosen but not served yet', async () => {
    getStatus.mockResolvedValue(filtered({ mode: 'scopes', effective: 'legacy', blockers: [] }));
    renderSetting();
    expect(await screen.findByText(/Faster search starts once the permissions of .* are up to date\./)).toBeTruthy();
  });

  it("adds the server's reason and reference to a refused change", async () => {
    getStatus.mockResolvedValue(filtered({ mode: 'scopes', effective: 'scopes', blockers: [] }));
    setFilter.mockRejectedValue({ type: 'AUTHORIZATION_ERROR', message: 'Only organization admins can change this', statusCode: 403, requestId: 'req-pf1' });
    renderSetting();
    expect(await screen.findByText(/use the faster search/)).toBeTruthy();
    fireEvent.click(screen.getByRole('combobox', { name: 'How search checks access' }));
    fireEvent.click(await screen.findByRole('option', { name: 'Classic check' }));
    const alert = await screen.findByRole('alert');
    await vi.waitFor(() =>
      expect(alert.textContent).toBe(
        'Could not change this setting. Try again.Only organization admins can change this. Reference: req-pf1'
      )
    );
  });

  it('announces a failed change and keeps the stored mode', async () => {
    getStatus.mockResolvedValue(filtered({ mode: 'scopes', effective: 'scopes', blockers: [] }));
    setFilter.mockRejectedValue(new Error('boom'));
    renderSetting();
    expect(await screen.findByText(/use the faster search/)).toBeTruthy();
    fireEvent.click(screen.getByRole('combobox', { name: 'How search checks access' }));
    fireEvent.click(await screen.findByRole('option', { name: 'Classic check' }));
    expect((await screen.findByRole('alert')).textContent).toBe('Could not change this setting. Try again.');
    await vi.waitFor(() => expect(getStatus).toHaveBeenCalledTimes(2));
    expect(screen.getByRole('combobox', { name: 'How search checks access' }).textContent).toBe('Faster search');
  });
});
