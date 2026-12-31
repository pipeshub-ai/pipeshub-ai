/** Failures, pages, polling and an account switch in place: each broke unnoticed in a mutated copy. */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { mutate } from 'swr';
import { refused, renderWithCache, source } from './fixtures';
import { useToastStore } from '@/lib/store/toast-store';
import { clearSessionCache } from '@/lib/api/session-cache';

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }));
vi.mock('@/lib/api', () => ({ apiClient: http }));
const nav = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn(), params: new URLSearchParams() }));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: nav.push, replace: nav.replace }),
  useSearchParams: () => nav.params,
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/config', () => ({ PermissionLockIcon: () => null, useUserPermission: () => true }));

import { CustomSourcePage } from '../custom-source-page';
import { CredentialSection } from '../credential-section';
import { HeldPeopleSection } from '../held-people-section';
import { ProblemsSection, SourceStatus } from '../source-status';

const CREDENTIAL = { clientId: 'cl_1', createdAt: '2026-12-25T09:00:00Z', lastUsedAt: null };
const HELD = { email: 'dana@example.com', released: true, seen: 'account-7' };

/** What each read answers; a test replaces the parts it is about. */
let answers: Record<string, (config?: { params?: { cursor?: string } }) => unknown>;
beforeEach(() => {
  for (const fn of Object.values(http)) fn.mockReset();
  nav.replace.mockReset();
  useToastStore.setState({ toasts: [] });
  answers = {
    connectors: () => ({ connectors: [source()] }),
    credentials: () => ({ credentials: [CREDENTIAL] }),
    'held-emails': () => ({ heldEmails: [HELD] }),
    problems: () => ({ problems: [] }),
    progress: () => ({ data: { recordCounts: { total: 0, indexed: 0, indexing: 0, failed: 0, indexingStatus: {} } } }),
    settings: () => ({ reopenNeeded: false }),
  };
  http.get.mockImplementation(async (url: string, config?: { params?: { cursor?: string } }) => ({
    data: await answers[url.split('/').pop() as string](config),
  }));
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const reads = (name: string) => http.get.mock.calls.filter(([url]) => String(url).endsWith(`/${name}`)).length;
const titles = () => useToastStore.getState().toasts.map((t) => t.title);
const openSource = () => {
  nav.params = new URLSearchParams('connectorType=Custom+Source&sourceId=src-1');
  return renderWithCache(<CustomSourcePage enabled switchKnown />);
};
const confirmIn = async (name: string) =>
  fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name }));

describe('a failed change is said, and nothing goes on as if it had worked', () => {
  it('removal', async () => {
    http.delete.mockRejectedValue(refused(500));
    openSource();
    fireEvent.click(await screen.findByRole('button', { name: 'Remove source' }));
    await confirmIn('Remove source');
    await waitFor(() => expect(titles()).toContain("Couldn't remove the source"));
    expect(nav.replace).not.toHaveBeenCalled();
  });

  it('pause', async () => {
    http.post.mockRejectedValue(refused(500));
    openSource();
    fireEvent.click(await screen.findByRole('button', { name: 'Pause' }));
    await waitFor(() => expect(titles()).toContain("Couldn't pause the source"));
  });

  it('revoke', async () => {
    http.delete.mockRejectedValue(refused(500));
    renderWithCache(<CredentialSection sourceId="src-1" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Revoke' }));
    await confirmIn('Revoke');
    await waitFor(() => expect(titles()).toContain("Couldn't revoke the credential"));
  });

  it('confirming a person: no success, and the list is read again', async () => {
    http.post.mockRejectedValue(refused(500));
    renderWithCache(<HeldPeopleSection sourceId="src-1" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Confirm dana@example.com' }));
    await confirmIn('Confirm');
    await waitFor(() => expect(titles()).toContain("Couldn't confirm the address"));
    expect(titles()).not.toContain('dana@example.com confirmed');
    await waitFor(() => expect(reads('held-emails')).toBe(2));
  });

  it('an answer that says nothing changed is not told as confirmed', async () => {
    http.post.mockResolvedValue({ data: { email: HELD.email, result: 'unchanged' } });
    renderWithCache(<HeldPeopleSection sourceId="src-1" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Confirm dana@example.com' }));
    await confirmIn('Confirm');
    await waitFor(() => expect(titles()).toContain('dana@example.com was not confirmed. Check the list and try again.'));
    // `unchanged` can mean the account changed since it was listed: the list is read again.
    await waitFor(() => expect(reads('held-emails')).toBe(2));
    expect(titles()).not.toContain('dana@example.com confirmed');
  });

  it('an account that is still being checked is said so, not told as confirmed', async () => {
    http.post.mockResolvedValue({ data: { email: HELD.email, result: 'checking' } });
    renderWithCache(<HeldPeopleSection sourceId="src-1" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Confirm dana@example.com' }));
    await confirmIn('Confirm');
    await waitFor(() => expect(titles()).toContain('This account is still being checked. Try again in a minute.'));
    expect(titles()).not.toContain('dana@example.com confirmed');
  });
});

describe('lists read page by page', () => {
  it.each([
    ['problems', 'No problems.', <ProblemsSection key="p" sourceId="src-1" />, 'problems'],
    ['held-emails', 'No addresses are waiting.', <HeldPeopleSection key="h" sourceId="src-1" />, 'heldEmails'],
  ])('%s: an empty page with more to come is not "none"', async (name, none, ui, field) => {
    answers[name] = () => ({ [field]: [], nextCursor: 'c1', hasMore: true });
    renderWithCache(ui);
    expect(await screen.findByRole('button', { name: 'Show more' })).toBeTruthy();
    expect(screen.queryByText(none)).toBeNull();
  });

  it.each([
    ['problems', 'No problems.', ProblemsSection, 'problems'],
    ['held-emails', 'No addresses are waiting.', HeldPeopleSection, 'heldEmails'],
  ])('%s: a failed re-read of an empty list is not "none"', async (name, none, Section, field) => {
    let fail = false;
    answers[name] = () => {
      if (fail) throw refused(503);
      return { [field]: [] };
    };
    // The default cache, so that the list can be read again from here; its own id, as that cache outlives the test.
    render(
      <Theme>
        <Section sourceId={`empty-${name}`} />
      </Theme>,
    );
    expect(await screen.findByText(none)).toBeTruthy();
    fail = true;
    await act(() => mutate((key) => Array.isArray(key) && key.includes(`empty-${name}`)));
    expect(await screen.findByRole('button', { name: 'Try again' })).toBeTruthy();
    expect(screen.queryByText(none)).toBeNull();
  });

  it('keeps the first held addresses and says when the next page fails', async () => {
    answers['held-emails'] = (config) => {
      if (config?.params?.cursor) throw refused(503);
      return { heldEmails: [HELD], nextCursor: 'c1' };
    };
    renderWithCache(<HeldPeopleSection sourceId="src-1" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Show more' }));
    expect((await screen.findByRole('alert')).textContent).toBe("Couldn't update the list. Try again.");
    expect(screen.getByText(HELD.email)).toBeTruthy();
  });

  it('keeps the first page and says when the next one fails, and reads pages by their cursor', async () => {
    const problem = (id: string) => ({ entity: 'item', id, code: 'x', message: 'Bad.', at: '2026-12-23T10:00:00Z' });
    let fail = true;
    answers.problems = (config) => {
      if (!config?.params?.cursor) return { problems: [problem('first')], nextCursor: 'c1' };
      if (fail) throw refused(503);
      return { problems: [problem('second')] };
    };
    renderWithCache(<ProblemsSection sourceId="src-1" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Show more' }));
    expect((await screen.findByRole('alert')).textContent).toBe("Couldn't update the list. Try again.");
    expect(screen.getByText('first')).toBeTruthy();
    fail = false;
    fireEvent.click(screen.getByRole('button', { name: 'Show more' }));
    expect(await screen.findByText('second')).toBeTruthy();
    expect(screen.getByText('first')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Show more' })).toBeNull();
  });
});

describe('what is read again by itself', () => {
  it('the status, while it is on screen', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderWithCache(<SourceStatus sourceId="src-1" />);
    await waitFor(() => expect(reads('progress')).toBe(1));
    await act(() => vi.advanceTimersByTimeAsync(16_000));
    expect(reads('progress')).toBeGreaterThan(1);
  });

  it('the sources, while one is being removed', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answers.connectors = () => ({ connectors: [source({ status: 'DELETING' })] });
    openSource();
    expect(await screen.findByText('Removing')).toBeTruthy();
    const before = reads('connectors');
    await act(() => vi.advanceTimersByTimeAsync(11_000));
    expect(reads('connectors')).toBeGreaterThan(before);
  });
});

describe('figures and credentials', () => {
  it('says how many records are in no other figure, so the figures add up', async () => {
    answers.progress = () => ({ data: { recordCounts: { total: 100, indexed: 60, indexing: 0, failed: 0, indexingStatus: {} } } });
    renderWithCache(<SourceStatus sourceId="src-1" />);
    expect((await screen.findByTestId('custom-source-count-notIndexed')).textContent).toBe('Not indexed40');
  });

  it('shows when the credential was last used', async () => {
    answers.credentials = () => ({ credentials: [{ ...CREDENTIAL, lastUsedAt: '2026-12-25T10:00:00Z' }] });
    renderWithCache(<CredentialSection sourceId="src-1" />);
    expect(await screen.findByText(/^Last used /)).toBeTruthy();
  });

  it('does not replace a credential another admin made meanwhile', async () => {
    let made = false;
    answers.credentials = () => ({ credentials: made ? [CREDENTIAL] : [] });
    renderWithCache(<CredentialSection sourceId="src-1" />);
    const create = await screen.findByRole('button', { name: 'Create credential' });
    made = true;
    fireEvent.click(create);
    expect(await screen.findByRole('button', { name: 'Renew' })).toBeTruthy();
    expect(http.post).not.toHaveBeenCalled();
  });
});

describe('a change of account or organization in place', () => {
  it('leaves no held address, secret, credential or open question of the old one', async () => {
    let posted = false;
    answers.credentials = () => ({ credentials: posted ? [CREDENTIAL] : [] });
    http.post.mockImplementation(async () => {
      posted = true;
      return { data: { clientId: 'cl_1', clientSecret: 'sk-old-org', createdAt: CREDENTIAL.createdAt } };
    });
    nav.params = new URLSearchParams('connectorType=Custom+Source&sourceId=src-1');
    // SWR's own cache: it is what the reset clears.
    render(
      <Theme>
        <CustomSourcePage enabled switchKnown />
      </Theme>,
    );
    fireEvent.click(await screen.findByRole('button', { name: 'Create credential' }));
    expect(await screen.findByText('sk-old-org')).toBeTruthy();
    expect(await screen.findByText('dana@example.com')).toBeTruthy();

    // The new organization's answers have not come yet.
    http.get.mockImplementation(() => new Promise(() => {}));
    act(() => clearSessionCache({ refetch: true }));

    for (const text of ['sk-old-org', 'dana@example.com', 'CRM notes', 'cl_1']) {
      expect(document.body.textContent).not.toContain(text);
    }
  });
});

describe('what was typed, after a change of account or organization in place', () => {
  it('is gone', async () => {
    nav.params = new URLSearchParams('connectorType=Custom+Source');
    renderWithCache(<CustomSourcePage enabled switchKnown />);
    fireEvent.click(await screen.findByRole('button', { name: 'New source' }));
    fireEvent.change(await screen.findByLabelText('Name'), { target: { value: 'Typed before' } });
    act(() => clearSessionCache({ refetch: true }));
    await waitFor(() => expect(screen.queryByDisplayValue('Typed before')).toBeNull());
  });
});
