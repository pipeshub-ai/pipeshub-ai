import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { refused, renderWithCache, source } from './fixtures';

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }));
vi.mock('@/lib/api', () => ({ apiClient: http }));
const nav = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn(), params: new URLSearchParams() }));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: nav.push, replace: nav.replace }),
  useSearchParams: () => nav.params,
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
const may = vi.hoisted(() => ({ create: true }));
vi.mock('@/config', () => ({
  PermissionLockIcon: () => <span data-testid="permission-lock" />,
  useUserPermission: (permission: string) => permission !== 'createConnector' || may.create,
}));

import { CustomSourcePage } from '../custom-source-page';

let sources: unknown[] = [];
function serve() {
  http.get.mockImplementation(async (url: string) => {
    if (url === '/api/v1/connectors') return { data: { connectors: sources } };
    if (url.endsWith('/settings')) return { data: { reopenNeeded: true, reopenReason: 'restore' } };
    if (url.endsWith('/credentials')) return { data: { credentials: [] } };
    if (url.endsWith('/progress')) return { data: { data: { recordCounts: { total: 0, indexed: 0, indexing: 0, failed: 0, indexingStatus: {} } } } };
    if (url.endsWith('/problems')) return { data: { problems: [], nextCursor: null } };
    return { data: { heldEmails: [], nextCursor: null } };
  });
}

beforeEach(() => {
  may.create = true;
  for (const fn of Object.values(http)) fn.mockReset();
  nav.push.mockReset();
  nav.replace.mockReset();
  nav.params = new URLSearchParams('connectorType=Custom+Source');
  sources = [source(), source({ _key: 'other', name: 'Drive', type: 'Drive' })];
  serve();
});

const open = (id = 'src-1') => {
  nav.params = new URLSearchParams(`connectorType=Custom+Source&sourceId=${id}`);
  return renderWithCache(<CustomSourcePage enabled switchKnown />);
};

describe('CustomSourcePage: the list', () => {
  it('lists custom sources only, and opens one', async () => {
    renderWithCache(<CustomSourcePage enabled switchKnown />);
    fireEvent.click(await screen.findByRole('button', { name: 'Manage CRM notes' }));
    expect(screen.queryByText('Drive')).toBeNull();
    expect(nav.push).toHaveBeenCalledWith('/workspace/connectors/team/?connectorType=Custom+Source&sourceId=src-1');
  });

  it('says when there are none', async () => {
    sources = [];
    renderWithCache(<CustomSourcePage enabled switchKnown />);
    expect(await screen.findByText('No custom sources yet')).toBeTruthy();
  });

  it('shows a skeleton while it loads', () => {
    http.get.mockReturnValue(new Promise(() => {}));
    const { container } = renderWithCache(<CustomSourcePage enabled switchKnown />);
    expect(container.querySelector('[data-list-skeleton]')).toBeTruthy();
    expect(screen.queryByText('No custom sources yet')).toBeNull();
  });

  it.each([
    [500, 'button', 'Try again'],
    [403, 'text', "You don't have access"],
  ])('does not read a %s as having none', async (status, kind, words) => {
    http.get.mockRejectedValue(refused(status));
    renderWithCache(<CustomSourcePage enabled switchKnown />);
    expect(kind === 'button' ? await screen.findByRole('button', { name: words }) : await screen.findByText(words)).toBeTruthy();
    expect(screen.queryByText('No custom sources yet')).toBeNull();
  });

  it('creates a source and goes to it', async () => {
    http.post.mockResolvedValue({ data: { connector: { connectorId: 'src-9' } } });
    renderWithCache(<CustomSourcePage enabled switchKnown />);
    fireEvent.click(await screen.findByRole('button', { name: 'New source' }));
    fireEvent.change(await screen.findByLabelText('Name'), { target: { value: 'Tickets' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create source' }));
    await waitFor(() =>
      expect(nav.push).toHaveBeenCalledWith('/workspace/connectors/team/?connectorType=Custom+Source&sourceId=src-9'),
    );
  });
});

it('offers no new source to an admin who may not create connectors', async () => {
  may.create = false;
  renderWithCache(<CustomSourcePage enabled switchKnown />);
  const button = await screen.findByRole<HTMLButtonElement>('button', { name: 'New source' });
  expect(button.disabled).toBe(true);
  expect(within(button).getByTestId('permission-lock')).toBeTruthy();
});

describe('CustomSourcePage: one source', () => {
  it('shows the source with its sections', async () => {
    open();
    expect(await screen.findByRole('heading', { name: 'CRM notes' })).toBeTruthy();
    expect(screen.getByText('Active')).toBeTruthy();
    expect(await screen.findByText('After a restore')).toBeTruthy();
    for (const title of ['Status', 'Credential', 'Problems', 'People on hold']) {
      expect(screen.getByText(title)).toBeTruthy();
    }
  });

  it("does not show another type's connector by its id", async () => {
    open('other');
    expect(await screen.findByText('Source not found')).toBeTruthy();
    expect(screen.queryByText('Credential')).toBeNull();
  });

  it('waits, not "not found", while a source just made is still being read', async () => {
    let release: (value: unknown) => void = () => {};
    const view = open('src-1');
    await screen.findByRole('heading', { name: 'CRM notes' });
    view.unmount();

    http.get.mockImplementation(() => new Promise((resolve) => (release = resolve)));
    const later = open('src-new');
    expect(later.container.querySelector('[data-list-skeleton]')).toBeTruthy();
    expect(screen.queryByText('Source not found')).toBeNull();
    release({ data: { connectors: [] } });
    expect(await screen.findByText('Source not found')).toBeTruthy();
  });

  it('pauses without a confirmation, and offers Resume', async () => {
    http.post.mockImplementation(async () => {
      sources = [source({ isActive: false })];
      return { data: {} };
    });
    open();
    fireEvent.click(await screen.findByRole('button', { name: 'Pause' }));

    expect(await screen.findByRole('button', { name: 'Resume' })).toBeTruthy();
    expect(screen.getByText(/refuses new content/)).toBeTruthy();
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(http.post).toHaveBeenCalledWith('/api/v1/connectors/src-1/toggle', { type: 'sync', enabled: false }, expect.anything());
  });

  it('says both that a source is closed and that it is paused, closed first', async () => {
    sources = [source({ isActive: false })];
    open();
    const closed = await screen.findByText('After a restore');
    const paused = screen.getByText(/refuses new content/);
    expect(closed.compareDocumentPosition(paused) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.queryByText(/stays readable/)).toBeNull();
  });

  it('does not promise that a paused source is readable while it cannot tell whether it is closed', async () => {
    sources = [source({ isActive: false })];
    const answer = http.get.getMockImplementation()!;
    http.get.mockImplementation(async (url: string, config?: unknown) => {
      if (url.endsWith('/settings')) throw new Error('unread');
      return answer(url, config);
    });
    open();
    expect(await screen.findByText(/refuses new content/)).toBeTruthy();
    expect(screen.queryByText(/stays readable/)).toBeNull();
  });

  it('removes only after a confirmation', async () => {
    http.delete.mockResolvedValue({ data: null });
    open();
    fireEvent.click(await screen.findByRole('button', { name: 'Remove source' }));
    const ask = await screen.findByRole('alertdialog');
    expect(ask.textContent).toContain('Remove CRM notes?');
    expect(http.delete).not.toHaveBeenCalled();
    fireEvent.click(within(ask).getByRole('button', { name: 'Remove source' }));

    await waitFor(() => expect(nav.replace).toHaveBeenCalledWith('/workspace/connectors/team/?connectorType=Custom+Source'));
    expect(http.delete).toHaveBeenCalledWith('/api/v1/connectors/src-1', { suppressErrorToast: true });
  });

  it('offers nothing to do on a source that is being removed', async () => {
    sources = [source({ status: 'DELETING' })];
    open();
    expect(await screen.findByText('Removing')).toBeTruthy();
    for (const name of ['Pause', 'Remove source', 'Create credential']) {
      expect(screen.queryByRole('button', { name })).toBeNull();
    }
  });
});

describe('CustomSourcePage: the Labs switch off', () => {
  const off = (id?: string, switchKnown = true) => {
    if (id) nav.params = new URLSearchParams(`connectorType=Custom+Source&sourceId=${id}`);
    return renderWithCache(<CustomSourcePage enabled={false} switchKnown={switchKnown} />);
  };

  it('lists what exists, without a way to create', async () => {
    off();
    expect(await screen.findByRole('button', { name: 'Manage CRM notes' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'New source' })).toBeNull();
  });

  it('lets the credential be revoked, so a leaked secret can be stopped, and offers nothing that adds', async () => {
    http.get.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') return { data: { connectors: sources } };
      if (url.endsWith('/credentials')) return { data: { credentials: [{ clientId: 'cl_1', createdAt: '2026-12-25T09:00:00Z', lastUsedAt: null }] } };
      if (url.endsWith('/held-emails')) return { data: { heldEmails: [{ email: 'dana@example.com', released: true, seen: 'account-7' }] } };
      if (url.endsWith('/problems')) return { data: { problems: [] } };
      return { data: { data: {} } };
    });
    http.delete.mockResolvedValue({ data: null });
    off('src-1');
    expect(await screen.findByRole('button', { name: 'Pause' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Remove source' })).toBeTruthy();
    expect(screen.getByText(/You can revoke the credential, pause or remove/)).toBeTruthy();
    expect(await screen.findByText('dana@example.com')).toBeTruthy();
    for (const name of ['Create credential', 'Renew', 'Confirm dana@example.com']) {
      expect(screen.queryByRole('button', { name })).toBeNull();
    }
    expect(screen.queryByText('Example requests')).toBeNull();

    fireEvent.click(await screen.findByRole('button', { name: 'Revoke' }));
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Revoke' }));
    await waitFor(() =>
      expect(http.delete).toHaveBeenCalledWith('/api/v1/connectors/src-1/ingest-admin/credentials/cl_1', expect.anything()),
    );
    expect(http.post).not.toHaveBeenCalled();
  });

  it('still says that a source is closed to readers, before that the switch is off', async () => {
    off('src-1');
    const closed = await screen.findByText('After a restore');
    const note = screen.getByText(/turned off in Labs/);
    expect(closed.compareDocumentPosition(note) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('does not offer to resume a paused source', async () => {
    sources = [source({ isActive: false })];
    off('src-1');
    expect(await screen.findByRole('button', { name: 'Remove source' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Resume' })).toBeNull();
  });

  it('goes back to the connectors after the last source is removed, not to an empty page', async () => {
    http.delete.mockImplementation(async () => {
      sources = sources.filter((s) => s._key !== 'src-1');
      return { data: null };
    });
    off('src-1');
    fireEvent.click(await screen.findByRole('button', { name: 'Remove source' }));
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Remove source' }));
    await waitFor(() => expect(http.delete).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 50));
    // The last word decides where the browser ends up.
    expect(nav.replace.mock.calls.at(-1)).toEqual(['/workspace/connectors/team/']);
  });

  it('shows nothing and goes back when there is no source', async () => {
    sources = [];
    const { container } = off();
    await waitFor(() => expect(nav.replace).toHaveBeenCalledWith('/workspace/connectors/team/'));
    expect(container.textContent).toBe('');
  });

  it('sends nobody away while the switch could not be read, and says so instead of a blank page', async () => {
    sources = [];
    off(undefined, false);
    expect(await screen.findByRole('button', { name: 'Try again' })).toBeTruthy();
    expect(nav.replace).not.toHaveBeenCalled();
  });
});
