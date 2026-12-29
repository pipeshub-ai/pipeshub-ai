import { execFileSync } from 'node:child_process';
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { refused, renderWithCache } from './fixtures';

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }));
vi.mock('@/lib/api', () => ({ apiClient: http }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { CredentialSection } from '../credential-section';
import { sampleRequests } from '../how-to-send';

const SECRET = 'sk-shown-once-4f9a';
const CREDENTIAL = { clientId: 'cl_1', createdAt: '2026-12-25T09:00:00Z', lastUsedAt: null };
const writeText = vi.fn(async () => {});
const logs = ['log', 'info', 'warn', 'error', 'debug'] as const;
let spies: ReturnType<typeof vi.spyOn>[] = [];

beforeEach(() => {
  for (const fn of Object.values(http)) fn.mockReset();
  writeText.mockClear();
  Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
  spies = logs.map((level) => vi.spyOn(console, level));
});
afterEach(() => spies.forEach((spy) => spy.mockRestore()));

const list = (...credentials: unknown[]) => ({ data: { credentials } });
const button = (name: string) => screen.getByRole('button', { name });

describe('CredentialSection', () => {
  it('offers no new credential while the switch is off, also when there is none', async () => {
    http.get.mockResolvedValue(list());
    renderWithCache(<CredentialSection sourceId="src-1" readOnly />);
    expect(await screen.findByText(/This source has no credential/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Create credential' })).toBeNull();
  });

  it('says there is none, makes one and shows its secret once; after closing it is nowhere', async () => {
    http.get.mockResolvedValueOnce(list()).mockResolvedValueOnce(list()).mockResolvedValue(list(CREDENTIAL));
    http.post.mockResolvedValue({ data: { clientId: 'cl_1', clientSecret: SECRET, createdAt: CREDENTIAL.createdAt } });
    const view = renderWithCache(<CredentialSection sourceId="src-1" />);

    fireEvent.click(await screen.findByRole('button', { name: 'Create credential' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(SECRET)).toBeTruthy();
    expect(within(dialog).getByText(/only time the secret is shown/)).toBeTruthy();
    expect(http.post).toHaveBeenCalledWith('/api/v1/connectors/src-1/ingest-admin/credentials', undefined, {
      suppressErrorToast: true,
    });

    fireEvent.click(within(dialog).getByRole('button', { name: 'Copy: Client secret' }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(SECRET));

    // A stray Escape would lose it for good.
    fireEvent.keyDown(dialog, { key: 'Escape' });
    expect(screen.getByText(SECRET)).toBeTruthy();

    fireEvent.click(within(dialog).getByRole('button', { name: "I've saved the secret" }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await screen.findByRole('button', { name: 'Renew' });

    expect(document.body.innerHTML).not.toContain(SECRET);
    expect(window.location.href).not.toContain(SECRET);
    expect(JSON.stringify([...view.cache.entries()])).not.toContain(SECRET);
    expect(JSON.stringify({ ...window.localStorage })).not.toContain(SECRET);
    expect(JSON.stringify({ ...window.sessionStorage })).not.toContain(SECRET);
    expect(document.cookie).not.toContain(SECRET);
    for (const spy of spies) expect(JSON.stringify(spy.mock.calls)).not.toContain(SECRET);
  });

  it('asks before renewing, and renews only on confirm', async () => {
    http.get.mockResolvedValue(list(CREDENTIAL));
    http.post.mockResolvedValue({ data: { clientId: 'cl_2', clientSecret: SECRET, createdAt: CREDENTIAL.createdAt } });
    renderWithCache(<CredentialSection sourceId="src-1" />);

    fireEvent.click(await screen.findByRole('button', { name: 'Renew' }));
    let ask = await screen.findByRole('alertdialog');
    expect(ask.textContent).toContain('stops working at once');
    fireEvent.click(within(ask).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(http.post).not.toHaveBeenCalled();

    fireEvent.click(button('Renew'));
    ask = await screen.findByRole('alertdialog');
    fireEvent.click(within(ask).getByRole('button', { name: 'Renew' }));
    expect(await screen.findByText(SECRET)).toBeTruthy();
    expect(http.post).toHaveBeenCalledTimes(1);
  });

  it('asks before revoking, then revokes that credential', async () => {
    http.get.mockResolvedValueOnce(list(CREDENTIAL)).mockResolvedValue(list());
    http.delete.mockResolvedValue({});
    renderWithCache(<CredentialSection sourceId="src-1" />);

    fireEvent.click(await screen.findByRole('button', { name: 'Revoke' }));
    expect(http.delete).not.toHaveBeenCalled();
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Revoke' }));

    expect(await screen.findByRole('button', { name: 'Create credential' })).toBeTruthy();
    expect(http.delete).toHaveBeenCalledWith('/api/v1/connectors/src-1/ingest-admin/credentials/cl_1', {
      suppressErrorToast: true,
    });
  });

  it('says a failed renewal may have stopped the old one', async () => {
    http.get.mockResolvedValue(list());
    http.post.mockRejectedValue(refused(503));
    renderWithCache(<CredentialSection sourceId="src-1" />);

    fireEvent.click(await screen.findByRole('button', { name: 'Create credential' }));
    expect((await screen.findByRole('alert')).textContent).toContain('the old one may have stopped working');
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('shows a failed read as a failure, not as having none, and reads again', async () => {
    http.get.mockRejectedValueOnce(refused(500)).mockResolvedValue(list());
    renderWithCache(<CredentialSection sourceId="src-1" />);

    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('button', { name: 'Create credential' })).toBeTruthy();
  });

  it('says when the person may not see it', async () => {
    http.get.mockRejectedValue(refused(403));
    renderWithCache(<CredentialSection sourceId="src-1" />);
    expect(await screen.findByText("You don't have access")).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Create credential' })).toBeNull();
  });

  it('shows a skeleton while it loads', () => {
    http.get.mockReturnValue(new Promise(() => {}));
    const { container } = renderWithCache(<CredentialSection sourceId="src-1" />);
    expect(container.querySelector('[data-list-skeleton]')).toBeTruthy();
  });
});

describe('sampleRequests', () => {
  it('pushes with the token the first request answered', () => {
    // A stand-in curl: the token request answers one, the push prints the headers it was given.
    const curl = `curl() { case "$*" in *client_credentials*) printf '{"access_token":"tok.en-1","token_type":"Bearer"}';; *) printf '%s\\n' "$@";; esac; }`;
    const said = execFileSync('sh', ['-c', `${curl}\n${sampleRequests('src-1', 'cl_1')}`], { encoding: 'utf8' });
    expect(said).toContain('Authorization: Bearer tok.en-1');
  });

  it('reads the secret from the environment and keeps ids inside quotes', () => {
    const sample = sampleRequests('src-1', "cl'; rm -rf /");
    expect(sample).toContain('client_secret="$CLIENT_SECRET"');
    expect(sample).toContain(`client_id='cl'\\''; rm -rf /'`);
  });
});
