import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { SWRConfig } from 'swr';
import '@/lib/i18n';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';

const get = vi.fn();
vi.mock('@/lib/api', () => ({ apiClient: { get: (...args: unknown[]) => get(...args) } }));
const push = vi.fn();
vi.mock('next/navigation', () => ({ useRouter: () => ({ push }) }));
const who = vi.hoisted(() => ({ isAdmin: true as boolean | null }));
vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: unknown) => unknown) => selector({ isAdmin: who.isAdmin, profile: { userId: 'u1' } }),
  selectIsAdmin: (s: { isAdmin: boolean | null }) => s.isAdmin,
}));

import { readSetupDone } from '../setup-status';
import { SetupList } from '../setup-list';

type Server = { llm?: unknown[]; embedding?: unknown[]; storage?: string | 400; unconfirmed?: boolean; smtp?: boolean; apps?: number; users?: number; lockedEmbedding?: boolean };
function serve(s: Server) {
  get.mockImplementation(async (url: string) => {
    if (url.endsWith('/ai-models')) return {
      data: {
        models: { llm: s.llm ?? [], embedding: s.embedding ?? [] },
        ...(s.lockedEmbedding !== undefined && { lockedModels: { embedding: { configured: s.lockedEmbedding } } }),
      },
    };
    if (url.endsWith('/storageConfig')) {
      if (s.storage === 400) throw { type: 'VALIDATION_ERROR', message: 'no storage', statusCode: 400 };
      return { data: { storageType: s.storage, confirmPending: s.unconfirmed } };
    }
    if (url.endsWith('/smtpConfig/status')) return { data: { configured: s.smtp ?? false } };
    if (url === '/api/v1/connectors') return { data: { connectors: Array.from({ length: s.apps ?? 0 }) } };
    if (url === '/api/v1/users') return { data: { users: [], pagination: { totalCount: s.users ?? 1 } } };
    throw new Error(`unexpected ${url}`);
  });
}

const ALL_DONE: Server = { llm: [{}], embedding: [{}], storage: 'local', smtp: true, apps: 1, users: 2 };

function renderList() {
  return render(
    <SWRConfig value={{ provider: () => new Map(), dedupingInterval: 0 }}>
      <Theme>
        <SetupList />
      </Theme>
    </SWRConfig>,
  );
}

beforeEach(() => {
  get.mockReset();
  useSetupRequiredStore.setState({ panel: null });
  push.mockReset();
  who.isAdmin = true;
  window.localStorage.clear();
  // The spotlight is its own test; the list tests start past it.
  window.localStorage.setItem('pipeshub:setup-list:spotlit:u1', '1');
});
afterEach(() => cleanup());

describe('readSetupDone', () => {
  it('reads each step from what the server has stored', async () => {
    serve({ llm: [{}], storage: 400, smtp: true, users: 3 });
    expect(await readSetupDone()).toEqual({
      model: true, embeddings: false, storage: false, app: false, mail: true, invite: true,
    });
  });

  it('keeps storage open until an admin has saved it once', async () => {
    serve({ storage: 'local', unconfirmed: true });
    expect((await readSetupDone()).storage).toBe(false);
  });

  it('fails when a read fails for any other reason, so the list is not shown wrong', async () => {
    get.mockRejectedValue({ type: 'NETWORK_ERROR', message: 'down', statusCode: 503 });
    await expect(readSetupDone()).rejects.toBeTruthy();
  });
});

describe('SetupList', () => {
  it('shows an admin the steps, with the next one first in line and its link', async () => {
    serve({ llm: [{}], storage: 'local' });
    renderList();
    expect(await screen.findByText('Set up PipesHub')).toBeTruthy();
    expect(screen.getByText('2 of 6 done. Most steps take a minute.')).toBeTruthy();
    // The next step is the only one with its hint.
    expect(screen.getByText('What makes your records searchable.')).toBeTruthy();
    fireEvent.click(screen.getByText('Choose embeddings'));
    expect(useSetupRequiredStore.getState().panel).toBe('embedding');
  });

  it('says invite waits on email while email is off', async () => {
    serve({});
    renderList();
    expect(await screen.findByText('Needs email')).toBeTruthy();
  });

  it('shows a member nothing and asks the server nothing', async () => {
    who.isAdmin = false;
    serve({});
    const { container } = renderList();
    await new Promise((r) => setTimeout(r, 0));
    expect(container.textContent).toBe('');
    expect(get).not.toHaveBeenCalled();
  });

  it('once everything is done, says so and can be put away for good', async () => {
    serve(ALL_DONE);
    const { unmount } = renderList();
    fireEvent.click(await screen.findByRole('button', { name: 'Hide setup list' }));
    expect(screen.queryByText("You're all set")).toBeNull();
    unmount();
    renderList();
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByText("You're all set")).toBeNull();
  });

  it('spotlights the list once, the first time; "Look around first" ends it for good', async () => {
    window.localStorage.clear();
    serve({});
    renderList();
    fireEvent.click(await screen.findByRole('button', { name: 'Look around first' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(window.localStorage.getItem('pipeshub:setup-list:spotlit:u1')).toBe('1');
  });

  it('the spotlight takes the focus as it shows, but not from where the person already is', async () => {
    window.localStorage.clear();
    serve({});
    const { unmount } = renderList();
    const start = await screen.findByRole('button', { name: 'Let’s start' });
    await waitFor(() => expect(document.activeElement).toBe(start));
    unmount();

    const message = document.body.appendChild(document.createElement('textarea'));
    message.focus();
    renderList();
    await screen.findByRole('button', { name: 'Let’s start' });
    await new Promise((r) => setTimeout(r, 0));
    expect(document.activeElement).toBe(message);
    message.remove();
  });

  it("the spotlight's start opens the first step left", async () => {
    window.localStorage.clear();
    serve({ llm: [{}] });
    renderList();
    fireEvent.click(await screen.findByRole('button', { name: 'Let’s start' }));
    expect(useSetupRequiredStore.getState().panel).toBe('embedding');
  });
});

describe('an embedding model set by someone else', () => {
  it('counts as done from what the server says, not from the caller\'s own list', async () => {
    serve({ lockedEmbedding: true });
    expect(await readSetupDone()).toMatchObject({ embeddings: true, locked: ['embeddings'] });
    serve({ embedding: [{}], lockedEmbedding: false });
    expect((await readSetupDone()).embeddings).toBe(false);
  });

  it('shows the card that says who can, instead of a setup panel', async () => {
    useSetupRequiredStore.setState({ missing: [], locked: [], panel: null });
    serve({ llm: [{}], lockedEmbedding: false });
    renderList();
    fireEvent.click(await screen.findByRole('button', { name: /embedding/i }));
    expect(useSetupRequiredStore.getState()).toMatchObject({ missing: ['embedding'], locked: ['embedding'], panel: null });
  });
});
