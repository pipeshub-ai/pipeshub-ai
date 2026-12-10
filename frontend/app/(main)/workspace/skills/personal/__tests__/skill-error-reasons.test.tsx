/**
 * Skills › what a refused call tells the user. The backend is faked at the axios
 * adapter, so every failure here is the `ProcessedError` the real `apiClient`
 * rejects with, and the toasts are the real store's (one shows at a time).
 *
 * - A save that lost a race (409 with `currentUpdatedAt`) offers "Reload", for
 *   the error envelope (`error.details`) and for the skills service's own body
 *   (`detail.*`) that servers before the envelope relay.
 * - A delete refused because agents use the skill names them, and the dialog
 *   now knows: the second confirm unassigns.
 * - Import, save and list failures keep the server's reason.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn(), useSkillsPageAction: () => null };
});
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));
vi.mock('@/app/components/ui/service-gate', () => ({
  ServiceGate: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) }));
vi.mock('@/lib/hooks/use-feature-flag-guard', () => ({ useFeatureFlagGuard: () => ({ ready: true }) }));

const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { clearSessionCache } = await import('@/lib/api/session-cache');
const { useToastStore } = await import('@/lib/store/toast-store');
const { installBrowserShims, renderInTheme } = await import('@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness');
const { useSkillsStore } = await import('../store');
const { SkillEditorPanel, DangerZone } = await import('../components/skill-editor-panel');
const { SkillImportDialog } = await import('../components/skill-import-dialog');
const { default: PersonalSkillsPage } = await import('../page');

const BASE = '/api/v1/skills';
const NAME = 'pdf-helper';
const SKILL = {
  name: NAME,
  description: 'Reads PDFs',
  body: 'Read the PDF.',
  version: '1.0.2',
  status: 'active',
  source: 'manual',
  category: null,
  subcategory: null,
  tags: [],
  related: [],
  requires: [],
  concepts: [],
  invocation: { user: false, model: true },
  arguments: [],
  resources: {},
  updatedAt: 1764000000000,
};
const CONFLICT_MESSAGE = 'This skill was changed by someone else. Reload it and try again.';
const CONFLICT_FIELDS = { currentUpdatedAt: 1764000009999, currentVersion: '1.0.3' };

const shown = () =>
  useToastStore
    .getState()
    .toasts.filter((t) => !t.isExiting && !t.isWaiting)
    .map((t) => ({ variant: t.variant, title: t.title, description: t.description, action: t.action?.label }));

beforeEach(() => {
  installBrowserShims();
  clearSessionCache();
  useToastStore.getState().clearAll();
  useSkillsStore.getState().reset();
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: 'u1', orgId: 'o1' }) });
});
afterEach(cleanup);

async function openEditorAndSave(putReply: { status: number; data: unknown }) {
  const reloaded = { ...SKILL, version: '1.0.3', updatedAt: CONFLICT_FIELDS.currentUpdatedAt };
  const api = fakeApi({
    [`GET ${BASE}/${NAME}`]: [{ status: 200, data: SKILL }, { status: 200, data: reloaded }],
    [`GET ${BASE}/commands/share-targets`]: { status: 200, data: { org: false, teams: [] } },
    [`PUT ${BASE}/${NAME}`]: [putReply, { status: 200, data: reloaded }],
    [`GET ${BASE}`]: { status: 200, data: { skills: [reloaded] } },
  });
  renderInTheme(<SkillEditorPanel />);
  act(() => useSkillsStore.getState().openEditEditor(NAME));
  await screen.findByDisplayValue('Reads PDFs');
  fireEvent.click(screen.getByRole('button', { name: 'Save' }));
  await waitFor(() => expect(api.count(`PUT ${BASE}/${NAME}`)).toBe(1));
  await waitFor(() => expect(shown()).toHaveLength(1));
  return api;
}

describe('skill editor › save that lost a race', () => {
  for (const [server, body] of [
    [
      'the error envelope (error.details)',
      { error: { code: 'HTTP_CONFLICT', message: CONFLICT_MESSAGE, requestId: 'req-9', details: CONFLICT_FIELDS } },
    ],
    ["the skills service's own body (detail.*), before the envelope", { detail: { message: CONFLICT_MESSAGE, ...CONFLICT_FIELDS } }],
  ] as const) {
    it(`offers Reload, and the next save sends the reloaded version: ${server}`, async () => {
      const api = await openEditorAndSave({ status: 409, data: body });

      expect(shown()).toEqual([
        {
          variant: 'warning',
          title: 'This skill was changed elsewhere',
          description: 'Reload the latest version, then re-apply your edits.',
          action: 'Reload',
        },
      ]);

      act(() => useToastStore.getState().toasts[0].action!.onClick!());
      await waitFor(() => expect(api.count(`GET ${BASE}/${NAME}`)).toBe(2));
      fireEvent.click(screen.getByRole('button', { name: 'Save' }));
      await waitFor(() => expect(api.count(`PUT ${BASE}/${NAME}`)).toBe(2));
      const puts = api.sent.filter((r) => r.method === 'PUT');
      expect(puts[0].config.headers['If-Match']).toBe(String(SKILL.updatedAt));
      expect(puts[1].config.headers['If-Match']).toBe(String(CONFLICT_FIELDS.currentUpdatedAt));
    });
  }

  it('a Reload clicked after the editor moved on to another skill loads nothing into it', async () => {
    const OTHER = 'csv-helper';
    const other = { ...SKILL, name: OTHER, description: 'Reads CSVs', updatedAt: 1764000005555 };
    const api = fakeApi({
      [`GET ${BASE}/${NAME}`]: { status: 200, data: SKILL },
      [`GET ${BASE}/${OTHER}`]: { status: 200, data: other },
      [`GET ${BASE}/commands/share-targets`]: { status: 200, data: { org: false, teams: [] } },
      [`PUT ${BASE}/${NAME}`]: { status: 409, data: { detail: { message: CONFLICT_MESSAGE, ...CONFLICT_FIELDS } } },
    });
    renderInTheme(<SkillEditorPanel />);
    act(() => useSkillsStore.getState().openEditEditor(NAME));
    await screen.findByDisplayValue('Reads PDFs');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(shown().map((t) => t.action)).toEqual(['Reload']));
    const reload = useToastStore.getState().toasts[0].action!.onClick!;

    act(() => useSkillsStore.getState().closeEditor());
    act(() => useSkillsStore.getState().openEditEditor(OTHER));
    await screen.findByDisplayValue('Reads CSVs');
    act(() => reload());
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
    });

    expect(api.count(`GET ${BASE}/${NAME}`)).toBe(1);
    expect(screen.getByDisplayValue('Reads CSVs')).toBeTruthy();
    expect(screen.queryByDisplayValue('Reads PDFs')).toBeNull();
  });

  it('a Reload that answers after the editor was closed and reopened on the same skill keeps the new edits', async () => {
    let answerReload: () => void = () => {};
    const stale = { ...SKILL, description: 'Reloaded elsewhere', updatedAt: CONFLICT_FIELDS.currentUpdatedAt };
    let gets = 0;
    fakeApi({
      [`GET ${BASE}/${NAME}`]: () => {
        gets += 1;
        if (gets !== 2) return { status: 200, data: SKILL };
        return new Promise((resolve) => {
          answerReload = () => resolve({ status: 200, data: stale });
        });
      },
      [`GET ${BASE}/commands/share-targets`]: { status: 200, data: { org: false, teams: [] } },
      [`PUT ${BASE}/${NAME}`]: { status: 409, data: { detail: { message: CONFLICT_MESSAGE, ...CONFLICT_FIELDS } } },
    });
    renderInTheme(<SkillEditorPanel />);
    act(() => useSkillsStore.getState().openEditEditor(NAME));
    await screen.findByDisplayValue('Reads PDFs');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(shown().map((t) => t.action)).toEqual(['Reload']));
    act(() => useToastStore.getState().toasts[0].action!.onClick!());
    await waitFor(() => expect(gets).toBe(2));

    act(() => useSkillsStore.getState().closeEditor());
    act(() => useSkillsStore.getState().openEditEditor(NAME));
    await waitFor(() => expect(gets).toBe(3));
    fireEvent.change(await screen.findByDisplayValue('Reads PDFs'), { target: { value: 'Reads PDFs and scans' } });
    await act(async () => {
      answerReload();
      await new Promise((resolve) => setTimeout(resolve, 20));
    });

    expect(screen.getByDisplayValue('Reads PDFs and scans')).toBeTruthy();
    expect(screen.queryByDisplayValue('Reloaded elsewhere')).toBeNull();
  });

  it('a Reload takes the sharing scope saved elsewhere, so choosing "Only you" again is saved', async () => {
    const command = { ...SKILL, invocation: { user: true, model: true }, scope: 'personal' };
    const reloaded = { ...command, scope: 'org', updatedAt: CONFLICT_FIELDS.currentUpdatedAt };
    const api = fakeApi({
      [`GET ${BASE}/${NAME}`]: [{ status: 200, data: command }, { status: 200, data: reloaded }],
      [`GET ${BASE}/commands/share-targets`]: { status: 200, data: { org: true, teams: [] } },
      [`PUT ${BASE}/${NAME}`]: [{ status: 409, data: { detail: { message: CONFLICT_MESSAGE, ...CONFLICT_FIELDS } } }, { status: 200, data: reloaded }],
      [`POST ${BASE}/${NAME}/publish`]: { status: 200, data: {} },
      [`GET ${BASE}`]: { status: 200, data: { skills: [reloaded] } },
    });
    renderInTheme(<SkillEditorPanel />);
    act(() => useSkillsStore.getState().openEditEditor(NAME));
    await screen.findByDisplayValue('Reads PDFs');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(shown().map((t) => t.action)).toEqual(['Reload']));
    act(() => useToastStore.getState().toasts[0].action!.onClick!());
    await waitFor(() => expect(api.count(`GET ${BASE}/${NAME}`)).toBe(2));
    act(() => useSkillsStore.getState().setEditorTab('command'));

    await waitFor(() =>
      expect((screen.getByRole('radio', { name: 'Everyone in your organization' }) as HTMLButtonElement).getAttribute('data-state')).toBe('checked')
    );
    fireEvent.click(screen.getByRole('radio', { name: 'Only you' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(api.count(`POST ${BASE}/${NAME}/publish`)).toBe(1));
    expect(api.sent.find((r) => r.method === 'POST')?.body).toEqual({ scope: 'personal' });
  });

  it("any other refusal keeps the server's reason under the editor's title", async () => {
    await openEditorAndSave({
      status: 400,
      data: { error: { code: 'HTTP_BAD_REQUEST', message: 'The description is longer than 1024 characters', requestId: 'req-3' } },
    });

    expect(shown()).toEqual([
      {
        variant: 'error',
        title: 'Failed to update skill',
        description: 'The description is longer than 1024 characters. Reference: req-3',
        action: undefined,
      },
    ]);
  });
});

describe('danger zone › delete refused because the skill is in use', () => {
  const inUse = {
    message: "Skill 'pdf-helper' is assigned to 2 agent(s). Retry with detach=true to unassign it from them first.",
    usedByAgents: [{ id: 'ag-1', name: 'Payroll' }],
    requiredBySkills: [],
    otherAgentCount: 1,
    otherSkillCount: 0,
  };

  for (const [server, body] of [
    ['the error envelope', { error: { code: 'HTTP_CONFLICT', message: inUse.message, requestId: 'req-5', details: { ...inUse, message: undefined } } }],
    ["the skills service's own body, before the envelope", { detail: inUse }],
  ] as const) {
    it(`names the agents, and the second confirm unassigns them: ${server}`, async () => {
      const api = fakeApi({
        [`GET ${BASE}/${NAME}/usage`]: { status: 200, data: { usedByAgents: [], requiredBySkills: [], otherAgentCount: 0, otherSkillCount: 0 } },
        [`DELETE ${BASE}/${NAME}`]: [{ status: 409, data: body }, { status: 200, data: { status: 'success' } }],
      });
      const onDone = vi.fn();
      renderInTheme(<DangerZone skillName={NAME} onDone={onDone} nestedHost={null} />);
      fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
      await waitFor(() => expect(api.count(`GET ${BASE}/${NAME}/usage`)).toBe(1));
      const confirm = async () => {
        fireEvent.change(await screen.findByRole('textbox'), { target: { value: NAME } });
        const buttons = screen.getAllByRole('button', { name: 'Delete' });
        fireEvent.click(buttons[buttons.length - 1]);
      };

      await confirm();
      await waitFor(() => expect(shown()).toHaveLength(1));
      expect(shown()).toEqual([
        {
          variant: 'error',
          title: 'Failed to delete skill',
          description:
            "It is assigned to: Payroll, 1 you can't see. Delete it again to unassign it from them, or deprecate it instead.",
          action: undefined,
        },
      ]);
      expect(await screen.findByText(/This skill is assigned to: Payroll, 1 you can't see\./)).toBeTruthy();
      expect(onDone).not.toHaveBeenCalled();

      await confirm();
      await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1));
      const deletes = api.sent.filter((r) => r.method === 'DELETE');
      expect(deletes.map((r) => r.config.params)).toEqual([{ detach: false }, { detach: true }]);
    });
  }
});

describe('danger zone › the confirm that unassigns is a fresh one', () => {
  it('a refusal clears the typed name, so clicking Delete again does not unassign the agents', async () => {
    const api = fakeApi({
      [`GET ${BASE}/${NAME}/usage`]: { status: 200, data: { usedByAgents: [], requiredBySkills: [], otherAgentCount: 0, otherSkillCount: 0 } },
      [`DELETE ${BASE}/${NAME}`]: [
        { status: 409, data: { detail: { message: 'in use', usedByAgents: [{ id: 'ag-1', name: 'Payroll' }], requiredBySkills: [] } } },
        { status: 200, data: { status: 'success' } },
      ],
    });
    renderInTheme(<DangerZone skillName={NAME} onDone={vi.fn()} nestedHost={null} />);
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(api.count(`GET ${BASE}/${NAME}/usage`)).toBe(1));
    fireEvent.change(await screen.findByRole('textbox'), { target: { value: NAME } });
    const lastDelete = () => {
      const buttons = screen.getAllByRole('button', { name: 'Delete' });
      return buttons[buttons.length - 1];
    };
    fireEvent.click(lastDelete());
    expect(await screen.findByText(/This skill is assigned to: Payroll\./)).toBeTruthy();

    expect((screen.getByRole('textbox') as HTMLInputElement).value).toBe('');
    fireEvent.click(lastDelete());
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    expect(api.count(`DELETE ${BASE}/${NAME}`)).toBe(1);
  });
});

describe('danger zone › a usage read that settles after a refusal', () => {
  it('does not erase the agents the refusal named, so the next confirm unassigns them', async () => {
    let failUsage: () => void = () => {};
    const api = fakeApi({
      [`GET ${BASE}/${NAME}/usage`]: () =>
        new Promise((resolve) => {
          failUsage = () => resolve({ status: 503, data: { error: { code: 'HTTP_SERVICE_UNAVAILABLE', message: 'Try again' } } });
        }),
      [`DELETE ${BASE}/${NAME}`]: [
        { status: 409, data: { detail: { message: 'in use', usedByAgents: [{ id: 'ag-1', name: 'Payroll' }], requiredBySkills: [] } } },
        { status: 200, data: { status: 'success' } },
      ],
    });
    const onDone = vi.fn();
    renderInTheme(<DangerZone skillName={NAME} onDone={onDone} nestedHost={null} />);
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(api.count(`GET ${BASE}/${NAME}/usage`)).toBe(1));
    const confirm = async () => {
      fireEvent.change(await screen.findByRole('textbox'), { target: { value: NAME } });
      const buttons = screen.getAllByRole('button', { name: 'Delete' });
      fireEvent.click(buttons[buttons.length - 1]);
    };

    await confirm();
    expect(await screen.findByText(/This skill is assigned to: Payroll\./)).toBeTruthy();
    await act(async () => {
      failUsage();
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    expect(screen.getByText(/This skill is assigned to: Payroll\./)).toBeTruthy();

    await confirm();
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1));
    const deletes = api.sent.filter((r) => r.method === 'DELETE');
    expect(deletes.map((r) => r.config.params)).toEqual([{ detach: false }, { detach: true }]);
  });
});

describe('import dialog', () => {
  const REFUSAL = 'The archive has no SKILL.md at its root';

  it('says why a preview was refused, in the dialog', async () => {
    fakeApi({
      [`POST ${BASE}/import/npm/preview`]: { status: 400, data: { error: { code: 'HTTP_BAD_REQUEST', message: REFUSAL, requestId: 'req-7' } } },
    });
    renderInTheme(<SkillImportDialog />);
    act(() => useSkillsStore.getState().openImportDialog());
    fireEvent.change(await screen.findByPlaceholderText(/npm install/), { target: { value: 'pdf-helper' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview' }));

    expect(await screen.findByText(REFUSAL)).toBeTruthy();
  });

  it("an import the server refuses keeps its reason under the dialog's title", async () => {
    fakeApi({
      [`POST ${BASE}/import/npm/preview`]: {
        status: 200,
        data: {
          name: NAME,
          description: 'Reads PDFs',
          version: '1.0.0',
          content: '---\nname: pdf-helper\n---\nRead.',
          resources: {},
          warnings: [],
          skippedBinaryResources: [],
          sourceLabel: 'npm: pdf-helper',
        },
      },
      // A 409 is said in the dialog itself (a taken name, a changed source); any other refusal is a toast.
      [`POST ${BASE}/import/npm/save`]: {
        status: 403,
        data: { error: { code: 'HTTP_FORBIDDEN', message: 'Skill imports are turned off', requestId: 'req-8' } },
      },
    });
    renderInTheme(<SkillImportDialog />);
    act(() => useSkillsStore.getState().openImportDialog());
    fireEvent.change(await screen.findByPlaceholderText(/npm install/), { target: { value: 'pdf-helper' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Import skill' }));

    await waitFor(() =>
      expect(shown()).toEqual([
        {
          variant: 'error',
          title: 'Failed to import skill',
          description: 'Skill imports are turned off. Reference: req-8',
          action: undefined,
        },
      ]),
    );
  });
});

describe('skills page', () => {
  it('says why the list did not load', async () => {
    fakeApi({
      [`GET ${BASE}`]: { status: 403, data: { error: { code: 'HTTP_FORBIDDEN', message: 'Skills are turned off for your organization', requestId: 'req-2' } } },
      [`GET ${BASE}/candidates/pending`]: { status: 200, data: { candidates: [] } },
    });
    renderInTheme(<PersonalSkillsPage />);

    expect(
      await screen.findByText('Failed to load skills. Skills are turned off for your organization. Reference: req-2'),
    ).toBeTruthy();
  });
});
