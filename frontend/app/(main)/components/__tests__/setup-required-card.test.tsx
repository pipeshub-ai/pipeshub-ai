/**
 * The setup card: what the last refused action needs. An admin gets the page that fixes it, a member is told
 * who can; a held question is asked again from it; the floating copy steps aside while a composer shows it.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import { SetupRequiredCard } from '../setup-required-card';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';

const who = vi.hoisted(() => ({ isAdmin: true as boolean | null }));

const catalog = vi.hoisted(() => vi.fn());
const unavailable = vi.hoisted(() => vi.fn(async () => ({ group: new Set<string>(), reasons: new Map() })));
vi.mock('@/app/(main)/chat/api', () => ({
  ChatApi: { fetchOrgLlmCatalog: catalog, fetchUnavailableModels: unavailable },
}));

vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: { isAdmin: boolean | null }) => unknown) => selector({ isAdmin: who.isAdmin }),
  selectIsAdmin: (s: { isAdmin: boolean | null }) => s.isAdmin,
}));

const card = (props: React.ComponentProps<typeof SetupRequiredCard> = {}) =>
  render(
    <Theme>
      <SetupRequiredCard {...props} />
    </Theme>,
  );

describe('SetupRequiredCard', () => {
  beforeEach(() => {
    who.isAdmin = true;
    useSetupRequiredStore.setState({ missing: [], locked: [], held: null, heldNeeds: [], composers: 0, panel: null });
    catalog.mockReset().mockResolvedValue({ models: [] });
  });
  afterEach(cleanup);

  it('SC-01 shows nothing while no action waits on setup', () => {
    card();
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('SC-02 opens the setup panel over the page, and hides itself behind it', () => {
    useSetupRequiredStore.getState().show(['llm']);
    card();
    expect(screen.getByText('Connect an AI model to continue')).toBeTruthy();
    expect(screen.queryByRole('link')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Connect a model' }));
    expect(useSetupRequiredStore.getState().panel).toBe('llm');
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('SC-03 tells a member, or a role not yet known, who can set it up', () => {
    for (const role of [false, null]) {
      who.isAdmin = role;
      useSetupRequiredStore.getState().show(['smtp']);
      card();
      expect(screen.queryByRole('link')).toBeNull();
      expect(screen.getByText("Workspace setup isn't finished")).toBeTruthy();
      expect(screen.getByText('Ask your workspace admin to finish setting up the workspace.')).toBeTruthy();
      cleanup();
    }
  });

  it('tells an admin who cannot set the embedding model who can, after what they can set', () => {
    useSetupRequiredStore.getState().show(['embedding', 'storage'], undefined, ['embedding']);
    card();
    fireEvent.click(screen.getByRole('button', { name: 'Choose storage' }));
    act(() => {
      useSetupRequiredStore.getState().openPanel(null);
      useSetupRequiredStore.getState().resolve(['storage']);
    });
    expect(screen.getByText("Embedding model isn't set up")).toBeTruthy();
    expect(screen.getByText(i18n.t('setupRequired.embedding.lockedBody'), { exact: false })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Review embeddings' })).toBeNull();

    // A chat model someone else manages: the admin is told to ask, with no button to set it.
    act(() => useSetupRequiredStore.getState().show(['llm'], undefined, ['llm']));
    expect(screen.getByText(i18n.t('setupRequired.managed.body'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Connect a model' })).toBeNull();
  });

  it('keeps a held question off a new chat, which has no slot yet', () => {
    useSetupRequiredStore.getState().show(['llm'], { slotId: 's1', question: 'hi' });
    card({ onAskAgain: () => true, shownSlotId: null });
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('still says who can, beside a held question', () => {
    useSetupRequiredStore.getState().show(['llm'], { slotId: 's1', question: 'hi' });
    useSetupRequiredStore.getState().show(['embedding'], undefined, ['embedding']);
    card({ onAskAgain: () => true });
    expect(screen.getByText(`Your question is saved: “hi” ${i18n.t('setupRequired.embedding.lockedBody')}`, { exact: false })).toBeTruthy();
    // That one done, the question still waits for its model: it is not offered to be asked yet.
    act(() => useSetupRequiredStore.getState().resolve(['embedding']));
    expect(screen.getByText(i18n.t('setupRequired.llm.title'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Ask it now' })).toBeNull();
    // A lock the question waits on is still known after another refusal.
    act(() => {
      useSetupRequiredStore.getState().show(['embedding'], { slotId: 's1', question: 'hi' }, ['embedding']);
      useSetupRequiredStore.getState().show(['storage']);
    });
    expect(useSetupRequiredStore.getState().locked).toEqual(['embedding']);
  });

  it('SC-04 asks a held question again, once, and clears the card', () => {
    const askAgain = vi.fn(() => true);
    useSetupRequiredStore.getState().show(['llm'], { slotId: 's1', question: 'What is our leave policy?' });
    card({ onAskAgain: askAgain });
    expect(screen.queryByRole('button', { name: 'Ask it now' })).toBeNull();
    act(() => useSetupRequiredStore.getState().resolve(['llm']));
    expect(screen.getByText(/Your question is saved: “What is our leave policy\?”/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Ask it now' }));
    expect(askAgain).toHaveBeenCalledExactlyOnceWith({ slotId: 's1', question: 'What is our leave policy?' });
    expect(useSetupRequiredStore.getState().held).toBeNull();
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('keeps a held question off other pages, and offers to ask it once set up', () => {
    useSetupRequiredStore.getState().show(['llm'], { slotId: 's1', question: 'hi' });
    const floating = card({ floating: true });
    expect(screen.queryByRole('status')).toBeNull();
    floating.unmount();
    useSetupRequiredStore.getState().resolve(['llm']);
    card({ onAskAgain: () => true, shownSlotId: 's1' });
    expect(screen.getByText('Ready to ask')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Ask it now' })).toBeTruthy();
    expect(screen.queryByRole('link')).toBeNull();
  });

  it('tells a member the same, whatever is missing', () => {
    who.isAdmin = false;
    useSetupRequiredStore.getState().show(['embedding', 'storage']);
    card();
    expect(screen.getByText('Ask your workspace admin to finish setting up the workspace.')).toBeTruthy();
  });

  it('names the missing model to a member, and offers the question only once a model is there', async () => {
    vi.useFakeTimers();
    try {
      who.isAdmin = false;
      catalog.mockRejectedValueOnce(new Error('down')).mockResolvedValueOnce({ models: [] }).mockResolvedValue({ models: [{}] });
      useSetupRequiredStore.getState().show(['llm'], { slotId: 's1', question: 'hi' });
      card({ onAskAgain: () => true, shownSlotId: 's1' });
      expect(screen.getByText('No AI model is set up yet')).toBeTruthy();
      // Neither an outage nor an empty answer is a model. The first look is at once, the next 30 s later.
      for (const wait of [0, 30_000]) {
        await act(() => vi.advanceTimersByTimeAsync(wait));
        expect(screen.queryByRole('button', { name: 'Ask it now' })).toBeNull();
      }
      await act(() => vi.advanceTimersByTimeAsync(30_000));
      expect(screen.getByText('Ready to ask')).toBeTruthy();
      expect(screen.getByRole('button', { name: 'Ask it now' })).toBeTruthy();
      await act(() => vi.advanceTimersByTimeAsync(90_000));
      expect(catalog).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps waiting while every model is limited to groups the member is not in', async () => {
    who.isAdmin = false;
    catalog.mockReset().mockResolvedValue({ models: [{ modelKey: 'finance' }] });
    unavailable.mockResolvedValueOnce({ group: new Set(['finance']), reasons: new Map() });
    useSetupRequiredStore.getState().show(['llm'], { slotId: 's1', question: 'hi' });
    card({ onAskAgain: () => true, shownSlotId: 's1' });
    await act(async () => {});
    expect(unavailable).toHaveBeenCalled();
    expect(screen.getByText('No AI model is set up yet')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Ask it now' })).toBeNull();
  });

  it('does not offer a question that waits for a model after a later refusal for something else', async () => {
    who.isAdmin = false;
    catalog.mockReset().mockResolvedValue({ models: [] });
    useSetupRequiredStore.getState().show(['llm'], { slotId: 's1', question: 'hi' });
    useSetupRequiredStore.getState().show(['storage']);
    card({ onAskAgain: () => true, shownSlotId: 's1' });
    await act(async () => {});
    expect(screen.getByText("Workspace setup isn't finished")).toBeTruthy();
    expect(catalog).toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Ask it now' })).toBeNull();
  });

  it('does not speak of a question when none is held', () => {
    who.isAdmin = false;
    useSetupRequiredStore.getState().show(['llm']);
    card({ floating: true });
    expect(screen.getByText('No AI model is set up yet')).toBeTruthy();
    expect(screen.queryByText(/ask your question here/)).toBeNull();
  });

  it('SC-05 dismisses', () => {
    useSetupRequiredStore.getState().show(['smtp']);
    card();
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    expect(useSetupRequiredStore.getState().missing).toEqual([]);
  });

  it('SC-06 floats only when no composer is on screen to hold it', () => {
    useSetupRequiredStore.getState().show(['smtp']);
    const unregister = useSetupRequiredStore.getState().registerComposer();
    card({ floating: true });
    expect(screen.queryByRole('status')).toBeNull();
    cleanup();
    unregister();
    card({ floating: true });
    expect(screen.getByRole('status')).toBeTruthy();
  });

  it('SC-07 opens email in the panel too, never another page', () => {
    useSetupRequiredStore.getState().show(['smtp']);
    card();
    expect(screen.queryByRole('link')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /mail|email/i }));
    expect(useSetupRequiredStore.getState().panel).toBe('smtp');
  });
});
