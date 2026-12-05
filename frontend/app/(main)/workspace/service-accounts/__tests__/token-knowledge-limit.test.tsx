import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, cleanup, waitFor, fireEvent } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import en from '@/lib/i18n/locales/en-US.json';

/**
 * A service token can be limited to some of what its service account can see,
 * the same way a personal access token can, and the limit can be changed later
 * without replacing the token.
 */

vi.mock('@/lib/store/toast-store', () => {
  const addToast = vi.fn();
  const state = { addToast };
  return {
    useToastStore: (selector: (s: typeof state) => unknown) => selector(state),
  };
});

vi.mock('react-i18next', () => {
  const lookup = (key: string): unknown => {
    let cur: unknown = en;
    for (const part of key.split('.')) {
      if (typeof cur !== 'object' || cur === null || !(part in cur)) return undefined;
      cur = (cur as Record<string, unknown>)[part];
    }
    return cur;
  };
  const t = (key: string, vars?: Record<string, unknown>) => {
    // Plural keys as i18next resolves them: key_one / key_other by count.
    const plural =
      typeof vars?.count === 'number' ? `${key}_${vars.count === 1 ? 'one' : 'other'}` : undefined;
    const cur = (plural !== undefined ? lookup(plural) : undefined) ?? lookup(key);
    if (typeof cur !== 'string') return key;
    return vars
      ? cur.replace(/\{\{(\w+)\}\}/g, (_m, name: string) => String(vars[name] ?? ''))
      : cur;
  };
  const value = { i18n: { language: 'en-US' }, t };
  return {
    initReactI18next: { type: '3rdParty', init: () => undefined },
    useTranslation: () => value,
  };
});

const PICKED_APP = '3f1c2a4e-9b7d-4c1a-8e2f-5a6b7c8d9e0f';
const OTHER_APP = '8a7b6c5d-4e3f-4a1b-9c8d-7e6f5a4b3c2d';

// The real picker browses the knowledge hub; this one picks a fixed source,
// and says whose knowledge hub it would browse.
vi.mock('@/chat/components/chat-panel/expansion-panels/connectors-collections', async () => {
  const { useKnowledgeHubViewer } = await import('@/app/(main)/knowledge-base/knowledge-hub-viewer');
  return {
    CollectionsTab: ({
      onSelectionChange,
    }: {
      onSelectionChange: (next: { apps: string[]; kb: string[]; recordGroups: string[]; records: string[] }) => void;
    }) => (
      <>
        <span>browsing as {useKnowledgeHubViewer() ?? 'yourself'}</span>
        <button
          type="button"
          onClick={() => onSelectionChange({ apps: [OTHER_APP], kb: [], recordGroups: [], records: [] })}
        >
          pick a source
        </button>
      </>
    ),
  };
});

const createToken = vi.fn();
const listTokens = vi.fn();
const updateKnowledgeLimit = vi.fn();

vi.mock('../api', () => ({
  ServiceTokensApi: {
    list: (...a: unknown[]) => listTokens(...a),
    getScopes: () =>
      Promise.resolve({
        scopes: [
          {
            name: 'kb:read',
            description: 'Read knowledge bases and records',
            category: 'Knowledge Base',
            requiresUserConsent: true,
          },
        ],
      }),
    revoke: vi.fn(),
    create: (...a: unknown[]) => createToken(...a),
    updateKnowledgeLimit: (...a: unknown[]) => updateKnowledgeLimit(...a),
  },
}));

import { ServiceAccountTokensPanel } from '../components/service-account-tokens-panel';

const tokens = en.workspace.serviceAccounts.tokens;
const limitCopy = en.knowledgeLimit;

const ACCOUNT = {
  id: '507f1f77bcf86cd799439012',
  slug: 'nightly-sync',
  fullName: 'Nightly sync',
  email: 'svc-nightly-sync-org@service.pipeshub.internal',
  isDisabled: false,
};

const TOKEN = {
  id: '507f1f77bcf86cd799439099',
  name: 'Release digest job',
  serviceAccountId: ACCOUNT.id,
  scopes: ['kb:read'],
  createdAt: '2026-11-01T00:00:00.000Z',
  expiresAt: '2027-11-01T00:00:00.000Z',
};

function renderPanel() {
  render(
    <Theme>
      <ServiceAccountTokensPanel open onOpenChange={() => {}} account={ACCOUNT} />
    </Theme>
  );
}

async function openMintForm() {
  renderPanel();
  fireEvent.click(await screen.findByRole('button', { name: new RegExp(tokens.newToken) }));
  fireEvent.change(screen.getByPlaceholderText(tokens.namePlaceholder), {
    target: { value: 'Release digest job' },
  });
  fireEvent.click(await screen.findByRole('checkbox'));
}

const mintButton = () => screen.getByRole('button', { name: tokens.mint }) as HTMLButtonElement;
const radio = (prefix: string, key: 'everything' | 'only') =>
  document.getElementById(`${prefix}-knowledge-limit-${key}`) as HTMLInputElement;

beforeEach(() => {
  listTokens.mockResolvedValue({ tokens: [] });
  createToken.mockResolvedValue({ token: { accessToken: 'phsvc_test' } });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('what a new service token can see', () => {
  it('defaults to everything the service account can see, and sends no limit', async () => {
    await openMintForm();

    expect(screen.getByText(limitCopy.serviceAccount.everything)).toBeTruthy();
    expect(screen.getByText(limitCopy.serviceAccount.help)).toBeTruthy();
    expect(radio('service-token', 'everything').checked).toBe(true);

    fireEvent.click(mintButton());

    await waitFor(() => expect(createToken).toHaveBeenCalledTimes(1));
    expect(createToken.mock.calls[0][0].knowledgeLimit).toBeUndefined();
  });

  it('will not create a token limited to nothing', async () => {
    await openMintForm();
    fireEvent.click(radio('service-token', 'only'));

    expect(screen.getByText(limitCopy.pickOne)).toBeTruthy();
    expect(mintButton().disabled).toBe(true);
  });

  it('lists what the service account can see, not what you can', async () => {
    await openMintForm();
    fireEvent.click(radio('service-token', 'only'));

    expect(screen.getByText(`browsing as ${ACCOUNT.id}`)).toBeTruthy();
  });

  it('sends the sources that were picked', async () => {
    await openMintForm();
    fireEvent.click(radio('service-token', 'only'));
    fireEvent.click(screen.getByRole('button', { name: 'pick a source' }));

    expect(mintButton().disabled).toBe(false);
    fireEvent.click(mintButton());

    await waitFor(() => expect(createToken).toHaveBeenCalledTimes(1));
    expect(createToken.mock.calls[0][0].knowledgeLimit).toEqual({
      apps: [OTHER_APP],
      recordGroups: [],
      records: [],
    });
  });
});

describe("changing what an existing service token can see", () => {
  it("says what each token can see", async () => {
    listTokens.mockResolvedValue({
      tokens: [
        { ...TOKEN, knowledgeLimit: { apps: [PICKED_APP], recordGroups: [], records: [] } },
        { ...TOKEN, id: '507f1f77bcf86cd799439098', name: 'Open token' },
      ],
    });
    renderPanel();

    expect(await screen.findByText(limitCopy.canSeeSome_one.replace('{{count}}', '1'))).toBeTruthy();
    expect(screen.getByText(limitCopy.serviceAccount.canSeeEverything)).toBeTruthy();
  });

  it('saves a new limit on the same token, and shows it', async () => {
    listTokens.mockResolvedValue({ tokens: [TOKEN] });
    const limited = { apps: [OTHER_APP], recordGroups: [], records: [] };
    updateKnowledgeLimit.mockResolvedValue({ token: { ...TOKEN, knowledgeLimit: limited } });
    renderPanel();

    fireEvent.click(
      await screen.findByRole('button', {
        name: tokens.changeAccessAria.replace('{{name}}', TOKEN.name),
      })
    );
    const save = screen.getByRole('button', { name: tokens.accessSave }) as HTMLButtonElement;
    // Nothing changed yet, so there is nothing to save.
    expect(save.disabled).toBe(true);

    fireEvent.click(radio(`service-token-access-${TOKEN.id}`, 'only'));
    expect(screen.getByText(`browsing as ${ACCOUNT.id}`)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'pick a source' }));
    fireEvent.click(save);

    await waitFor(() => expect(updateKnowledgeLimit).toHaveBeenCalledTimes(1));
    expect(updateKnowledgeLimit).toHaveBeenCalledWith(TOKEN.id, ACCOUNT.id, limited);
    expect(await screen.findByText(limitCopy.canSeeSome_one.replace('{{count}}', '1'))).toBeTruthy();
  });

  it('lifts a limit by choosing everything, which it sends as null', async () => {
    listTokens.mockResolvedValue({
      tokens: [{ ...TOKEN, knowledgeLimit: { apps: [PICKED_APP], recordGroups: [], records: [] } }],
    });
    updateKnowledgeLimit.mockResolvedValue({ token: TOKEN });
    renderPanel();

    fireEvent.click(
      await screen.findByRole('button', {
        name: tokens.changeAccessAria.replace('{{name}}', TOKEN.name),
      })
    );
    // The editor opens on the token's current limit.
    expect(radio(`service-token-access-${TOKEN.id}`, 'only').checked).toBe(true);

    fireEvent.click(radio(`service-token-access-${TOKEN.id}`, 'everything'));
    fireEvent.click(screen.getByRole('button', { name: tokens.accessSave }));

    await waitFor(() => expect(updateKnowledgeLimit).toHaveBeenCalledWith(TOKEN.id, ACCOUNT.id, null));
    expect(await screen.findByText(limitCopy.serviceAccount.canSeeEverything)).toBeTruthy();
  });

  it('can save the same limit again after a failed save that landed', async () => {
    const limited = { apps: [OTHER_APP], recordGroups: [], records: [] };
    listTokens.mockResolvedValueOnce({ tokens: [TOKEN] });
    // The limit was stored, but what followed it failed.
    listTokens.mockResolvedValue({ tokens: [{ ...TOKEN, knowledgeLimit: limited }] });
    updateKnowledgeLimit.mockRejectedValueOnce(new Error('revocation failed'));
    updateKnowledgeLimit.mockResolvedValue({ token: { ...TOKEN, knowledgeLimit: limited } });
    renderPanel();

    fireEvent.click(
      await screen.findByRole('button', {
        name: tokens.changeAccessAria.replace('{{name}}', TOKEN.name),
      })
    );
    fireEvent.click(radio(`service-token-access-${TOKEN.id}`, 'only'));
    fireEvent.click(screen.getByRole('button', { name: 'pick a source' }));
    fireEvent.click(screen.getByRole('button', { name: tokens.accessSave }));
    await waitFor(() => expect(listTokens).toHaveBeenCalledTimes(2));

    const save = screen.getByRole('button', { name: tokens.accessSave }) as HTMLButtonElement;
    await waitFor(() => expect(save.disabled).toBe(false));
    fireEvent.click(save);
    await waitFor(() => expect(updateKnowledgeLimit).toHaveBeenCalledTimes(2));
  });
});
