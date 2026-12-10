/**
 * A refused export or import says the server's reason. The backend is faked at
 * the axios adapter, so each failure is the `ProcessedError` the real
 * `apiClient` rejects with (not the axios error the dialogs used to read).
 */
import React from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

const { push, versions } = vi.hoisted(() => ({ push: vi.fn(), versions: vi.fn() }));

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});
vi.mock('next/navigation', () => ({ useRouter: () => ({ push, replace: vi.fn() }) }));
vi.mock('../../api', () => ({ AgentsApi: { listAgentVersions: versions } }));

const { i18n } = await import('@/lib/i18n');
const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { useToastStore } = await import('@/lib/store/toast-store');
const { ImportAgentDialog } = await import('../import-agent-dialog');
const { ExportAgentDialog } = await import('../export-agent-dialog');

const EXPORT = {
  format: 'pipeshub.agent-config',
  schemaVersion: 1,
  exportedAt: 1,
  source: { agentVersion: 3, digest: null },
  agent: { name: 'Support triage', models: [], toolsets: [], mcpServers: [], knowledge: [], skills: [] },
  policy: {},
  excluded: [],
};

const MODELS = { 'GET /api/v1/configurationManager/ai-models/available/llm': { status: 200, data: { models: [] } } };

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});

beforeEach(() => {
  globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} } as never;
  vi.clearAllMocks();
  useToastStore.getState().clearAll();
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: 'u1', orgId: 'o1' }) });
});
afterEach(cleanup);

async function importFile() {
  render(
    <Theme>
      <ImportAgentDialog open onOpenChange={vi.fn()} />
    </Theme>,
  );
  const file = new File([JSON.stringify(EXPORT)], 'support.agent.json', { type: 'application/json' });
  fireEvent.change(screen.getByLabelText('Agent file'), { target: { files: [file] } });
  await screen.findByText('Import “Support triage”');
  fireEvent.click(screen.getByRole('button', { name: 'Import' }));
}

describe('agent import refused', () => {
  it("shows the server's reason from a body that is not Node's envelope, with its reference", async () => {
    fakeApi({
      ...MODELS,
      'POST /api/v1/agents/import': {
        status: 413,
        data: { message: 'The agent file is larger than this server accepts', requestId: 'req-9' },
      },
    });
    await importFile();

    expect(await screen.findByText('The agent file is larger than this server accepts. Reference: req-9')).toBeTruthy();
    expect(push).not.toHaveBeenCalled();
  });

  it('shows the generic line, not technical text', async () => {
    fakeApi({
      ...MODELS,
      'POST /api/v1/agents/import': { status: 400, data: { error: { message: 'TypeError: x is undefined' } } },
    });
    await importFile();

    expect(await screen.findByText(i18n.t('agentTransfer.import.failed'))).toBeTruthy();
    expect(screen.queryByText(/TypeError/)).toBeNull();
  });
});

describe('agent export refused', () => {
  it("says the export failed and why, in the server's words", async () => {
    versions.mockResolvedValue({ versions: [{ version: 1 }], latestVersion: 1, latestDigest: '', unpublishedChanges: false });
    fakeApi({
      'GET /api/v1/agents/agent-a/export': {
        status: 403,
        data: { error: { code: 'HTTP_FORBIDDEN', message: 'Only the agent owner can export it', requestId: 'req-3' } },
      },
    });
    render(
      <Theme>
        <ExportAgentDialog open onOpenChange={vi.fn()} agentKey="agent-a" agentName="Support triage" />
      </Theme>,
    );
    await screen.findByText('Version 1 (live)');
    fireEvent.click(screen.getByRole('button', { name: i18n.t('agentTransfer.export.download') }));

    const failed = i18n.t('agentTransfer.export.failed').replace(/\.?$/, '.');
    expect(await screen.findByText(`${failed} Only the agent owner can export it. Reference: req-3`)).toBeTruthy();
  });
});
