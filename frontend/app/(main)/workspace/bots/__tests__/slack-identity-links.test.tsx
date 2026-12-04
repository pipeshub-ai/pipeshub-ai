import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, cleanup, fireEvent, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import en from '@/lib/i18n/locales/en-US.json';

const getSlackIdentityLinks = vi.fn();
const revokeSlackIdentityLink = vi.fn();
vi.mock('../api', () => ({
  BotsApi: {
    getSlackIdentityLinks: (...a: unknown[]) => getSlackIdentityLinks(...a),
    revokeSlackIdentityLink: (...a: unknown[]) => revokeSlackIdentityLink(...a),
  },
}));
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), update: vi.fn() }));
vi.mock('@/lib/store/toast-store', () => ({ toast, isToastActive: () => false }));

import { SlackIdentityLinks } from '../components/slack-identity-links';
import { refusal } from '../../__tests__/refusal';

const words = en.workspace.bots.identityLinks;
const link = {
  teamId: 'T0HOME',
  slackUserId: 'U0ALICE',
  slackName: 'Alice',
  userId: 'u1',
  email: 'alice@example.com',
  fullName: 'Alice A',
  linkedAt: '2026-11-13T00:00:00Z',
  active: true,
};

const renderIt = () => render(<Theme><SlackIdentityLinks /></Theme>);

beforeEach(() => {
  getSlackIdentityLinks.mockReset();
  revokeSlackIdentityLink.mockReset();
});
afterEach(() => cleanup());

describe('SlackIdentityLinks (R38-IDENT SEC-C-03 admin view)', () => {
  it('names each Slack person and the account they act as', async () => {
    getSlackIdentityLinks.mockResolvedValue([link, { ...link, slackUserId: 'U0BOB', slackName: 'Bob', active: false, email: null, fullName: null }]);
    renderIt();
    expect(await screen.findByText('Alice A')).toBeTruthy();
    expect(screen.getByText('alice@example.com')).toBeTruthy();
    expect(screen.getByText(words.inactive)).toBeTruthy();
  });

  it('unlinks a person and reloads', async () => {
    getSlackIdentityLinks.mockResolvedValueOnce([link]).mockResolvedValueOnce([]);
    revokeSlackIdentityLink.mockResolvedValue(undefined);
    renderIt();
    fireEvent.click(await screen.findByText(words.remove));
    await waitFor(() => expect(screen.getByText(words.empty)).toBeTruthy());
    expect(revokeSlackIdentityLink).toHaveBeenCalledWith('T0HOME', 'U0ALICE');
  });

  it('says so, and why, when the list cannot load', async () => {
    getSlackIdentityLinks.mockRejectedValue(refusal(403, 'Only an admin can see the Slack links'));
    renderIt();
    expect(
      await screen.findByText(`${words.loadFailed} Only an admin can see the Slack links. Reference: req-e9e`),
    ).toBeTruthy();
  });

  it('says why an unlink was refused', async () => {
    getSlackIdentityLinks.mockResolvedValue([link]);
    revokeSlackIdentityLink.mockRejectedValue(refusal(404, 'Alice already unlinked her account'));
    renderIt();
    fireEvent.click(await screen.findByText(words.remove));
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(words.removeFailed, {
        description: 'Alice already unlinked her account. Reference: req-e9e',
        showCloseButton: true,
      }),
    );
  });
});
