import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import '@/lib/__tests__/test-i18n';

const h = vi.hoisted(() => ({
  get: vi.fn(),
  listConversations: vi.fn(),
  update: vi.fn(),
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => '/projects',
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock('@/chat/project-api', async (importActual) => ({
  ...(await importActual<typeof import('@/chat/project-api')>()),
  ProjectApi: { get: h.get, listConversations: h.listConversations, update: h.update },
}));
vi.mock('@/chat/utils/fetch-models-for-context', () => ({ fetchModelsForContext: vi.fn(async () => []) }));
vi.mock('@/chat/hooks/use-project-scope-hydration', () => ({ useProjectScopeHydration: () => {} }));
vi.mock('@/chat/components/chat-input', () => ({ ChatInput: () => null }));
vi.mock('@/app/components/share', () => ({ ShareSidebar: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => <div role="status" /> }));
vi.mock('@/app/components/sidebar/sidebar-expand-button', () => ({ SidebarExpandButton: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));
vi.mock('@/lib/hooks/use-can-hover', () => ({ useCanHover: () => true }));
vi.mock('../settings-panel', () => ({
  // Stands in for the Tools card: toggles one tool the way the real card does.
  ProjectSettingsPanel: ({ instructionsDraft, onStartEditInstructions, onSaveInstructions, onToolsChange, onConnectorsChange }: {
    instructionsDraft: string;
    onStartEditInstructions: () => void;
    onSaveInstructions: () => void;
    onToolsChange: (update: (tools: string[]) => string[]) => void;
    onConnectorsChange: (patch: object) => void;
  }) => (
    <>
      <p>Draft: {instructionsDraft}</p>
      <button type="button" onClick={onStartEditInstructions}>Edit instructions</button>
      <button type="button" onClick={onSaveInstructions}>Save instructions</button>
      <button type="button" onClick={() => onToolsChange((tools) => [...tools, 'jira.search'])}>Add Jira</button>
      <button type="button" onClick={() => onToolsChange((tools) => tools.filter((tool) => tool !== 'hidden-1'))}>Untick a tool</button>
      <button
        type="button"
        onClick={() =>
          onConnectorsChange({
            knowledgeScope: { apps: ['app-1'], kb: [], records: ['hidden-b'] },
            appliedFilters: { apps: [], kb: [], records: [{ id: 'hidden-b', name: '', nodeType: 'hidden', connector: '' }] },
          })
        }
      >
        Untick a source
      </button>
      <button
        type="button"
        onClick={() =>
          onConnectorsChange({
            knowledgeScope: { apps: ['app-1', 'app-2'], kb: [], records: ['hidden-a', 'hidden-b'] },
            appliedFilters: {
              apps: [],
              kb: [],
              records: ['hidden-a', 'hidden-b'].map((id) => ({ id, name: '', nodeType: 'hidden', connector: '' })),
            },
          })
        }
      >
        Tick a connector
      </button>
    </>
  ),
}));
vi.mock('../chat-defaults-card', () => ({ ChatDefaultsCard: () => null }));
vi.mock('../about-card', () => ({ AboutCard: () => null }));
vi.mock('../project-sharing-settings', () => ({ ProjectSharingSettings: () => null }));
vi.mock('@/chat/sidebar/dialogs', () => ({
  // Stands in for the rename dialog: reports a saved rename the way the real one does.
  EditProjectDialog: ({ project, onSaved }: { project: { name: string }; onSaved: (p: object) => void }) => (
    <button type="button" onClick={() => onSaved({ ...project, name: 'Renamed plan', role: undefined })}>Save rename</button>
  ),
  DeleteProjectDialog: () => null,
  LeaveProjectDialog: () => null,
}));

import { clearSessionCache } from '@/lib/api/session-cache';
import { useProjectDetail } from '@/chat/hooks/use-project-detail';
import { ProjectWorkspaceRedesigned } from '../project-workspace-redesigned';
import { useToastStore } from '@/lib/store/toast-store';

const PROJECT = { _id: 'p1', name: 'Launch plan', color: '#f00', role: 'owner', tools: [], members: [], instructions: '' };

async function renderWorkspace() {
  render(<Theme><ProjectWorkspaceRedesigned projectId="p1" /></Theme>);
  await screen.findByRole('button', { name: 'Add Jira' });
}

/** What the project chat and the project sidebar read. */
const readCache = () => renderHook(() => useProjectDetail('p1').project);

beforeEach(() => {
  vi.clearAllMocks();
  clearSessionCache();
  h.get.mockResolvedValue(PROJECT);
  h.listConversations.mockResolvedValue({ conversations: [], pagination: { totalCount: 0 } });
});

afterEach(() => cleanup());

describe('project workspace and the shared project cache', () => {
  it('puts the loaded project in the cache, so a reader shows it at once', async () => {
    await renderWorkspace();

    const reader = readCache();

    expect(reader.result.current?.name).toBe('Launch plan');
  });

  it('shows a rename to the cache readers without a request, keeping the role', async () => {
    // The project sidebar is mounted next to the workspace.
    const reader = readCache();
    await renderWorkspace();
    await waitFor(() => expect(reader.result.current?.name).toBe('Launch plan'));
    const requests = h.get.mock.calls.length;

    fireEvent.click(screen.getByRole('button', { name: 'Save rename' }));

    await waitFor(() => expect(reader.result.current?.name).toBe('Renamed plan'));
    expect(reader.result.current?.role).toBe('owner');
    expect(h.get).toHaveBeenCalledTimes(requests);
  });

  it('shows a tool toggle to the cache readers', async () => {
    h.update.mockResolvedValue({ ...PROJECT, tools: ['jira.search'] });
    const reader = readCache();
    await renderWorkspace();
    await waitFor(() => expect(reader.result.current?.name).toBe('Launch plan'));
    const requests = h.get.mock.calls.length;

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Add Jira' }));
    });

    await waitFor(() => expect(reader.result.current?.tools).toEqual(['jira.search']));
    expect(h.get).toHaveBeenCalledTimes(requests);
  });
});

describe('a source the person cannot open', () => {
  it('is named for removal when it was unticked, and only that one', async () => {
    const node = (id: string) => ({ id, name: '', nodeType: 'hidden', connector: '', unavailable: true });
    h.get.mockResolvedValue({
      ...PROJECT,
      knowledgeScope: { apps: ['app-1'], kb: [], records: ['hidden-a', 'hidden-b'] },
      appliedFilters: { apps: [], kb: [], records: [node('hidden-a'), node('hidden-b')] },
    });
    h.update.mockResolvedValue(PROJECT);
    await renderWorkspace();

    fireEvent.click(screen.getByRole('button', { name: 'Untick a source' }));

    await waitFor(() => expect(h.update).toHaveBeenCalledTimes(1));
    expect(h.update.mock.calls[0][1].removeSources).toEqual(['hidden-a']);
  });

  describe('two quick edits, with a source somebody else added in the answer to the first', () => {
    const node = (id: string) => ({ id, name: '', nodeType: 'hidden', connector: '', unavailable: true });
    const holding = (...ids: string[]) => ({
      ...PROJECT,
      knowledgeScope: { apps: ['app-1'], kb: [], records: ids },
      appliedFilters: { apps: [], kb: [], records: ids.map(node) },
    });

    const edit = async (first: string, second: string, answered: object) => {
      h.get.mockResolvedValue(holding('hidden-a', 'hidden-b'));
      let answer = (_: object) => {};
      h.update.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; })).mockResolvedValue(answered);
      await renderWorkspace();
      fireEvent.click(screen.getByRole('button', { name: first }));
      await waitFor(() => expect(h.update).toHaveBeenCalledTimes(1));
      fireEvent.click(screen.getByRole('button', { name: second }));
      await act(async () => answer(answered));
      await waitFor(() => expect(h.update).toHaveBeenCalledTimes(2));
      return h.update.mock.calls.map((call) => call[1].removeSources);
    };

    it('removes only the one that was unticked', async () => {
      const sent = await edit('Tick a connector', 'Untick a source', holding('hidden-a', 'hidden-b', 'hidden-new'));
      expect(sent).toEqual([undefined, ['hidden-a']]);
    });

    it('removes nothing when nothing was unticked', async () => {
      const sent = await edit('Tick a connector', 'Tick a connector', holding('hidden-a', 'hidden-b', 'hidden-new'));
      expect(sent).toEqual([undefined, undefined]);
    });
  });
});

describe("a tool that is not the person's own", () => {
  it('is named for removal when it was unticked, and only that one', async () => {
    h.get.mockResolvedValue({ ...PROJECT, tools: ['hidden-1', 'hidden-2'] });
    h.update.mockResolvedValue({ ...PROJECT, tools: ['hidden-2'] });
    await renderWorkspace();

    fireEvent.click(screen.getByRole('button', { name: 'Untick a tool' }));

    await waitFor(() => expect(h.update).toHaveBeenCalledWith('p1', { tools: ['hidden-2'], removeTools: ['hidden-1'] }));
  });
});

describe('a refused project change', () => {
  it('shows what is saved now when someone else saved first', async () => {
    h.update.mockRejectedValue({ type: 'CONFLICT', statusCode: 409, message: 'The project was changed while you were saving.' });
    const reader = readCache();
    await renderWorkspace();
    h.get.mockResolvedValue({ ...PROJECT, tools: ['slack.send'] });

    fireEvent.click(screen.getByRole('button', { name: 'Add Jira' }));

    await waitFor(() => expect(reader.result.current?.tools).toEqual(['slack.send']));
  });

  it('reloads when the tools could not be checked, so the next change is sent with what the server can place', async () => {
    h.get.mockResolvedValue({ ...PROJECT, tools: ['mcp_git_list'] });
    h.update.mockRejectedValueOnce({ type: 'SERVER_ERROR', statusCode: 503, message: "Tools can't be checked right now." });
    h.update.mockResolvedValue({ ...PROJECT, tools: ['hidden-1', 'jira.search'] });
    const reader = readCache();
    await renderWorkspace();
    h.get.mockResolvedValue({ ...PROJECT, tools: ['hidden-1'] });

    fireEvent.click(screen.getByRole('button', { name: 'Add Jira' }));
    await waitFor(() => expect(reader.result.current?.tools).toEqual(['hidden-1']));
    fireEvent.click(screen.getByRole('button', { name: 'Add Jira' }));

    await waitFor(() => expect(h.update).toHaveBeenLastCalledWith('p1', { tools: ['hidden-1', 'jira.search'] }));
  });

  it('reloads when the sources could not be checked', async () => {
    h.update.mockRejectedValue({ type: 'SERVER_ERROR', statusCode: 503, message: "Sources can't be checked right now." });
    const reader = readCache();
    await renderWorkspace();
    h.get.mockResolvedValue({ ...PROJECT, knowledgeScope: { apps: ['app-now'], kb: [] }, appliedFilters: { apps: [], kb: [] } });

    fireEvent.click(screen.getByRole('button', { name: 'Tick a connector' }));

    await waitFor(() => expect(reader.result.current?.knowledgeScope?.apps).toEqual(['app-now']));
  });

  it('keeps what was unticked while the reload was on its way', async () => {
    const node = (id: string) => ({ id, name: '', nodeType: 'hidden', connector: '', unavailable: true });
    const stored = {
      ...PROJECT,
      tools: ['hidden-1'],
      knowledgeScope: { apps: ['app-1'], kb: [], records: ['hidden-a', 'hidden-b'] },
      appliedFilters: { apps: [], kb: [], records: [node('hidden-a'), node('hidden-b')] },
    };
    h.get.mockResolvedValue(stored);
    h.update.mockRejectedValueOnce({ type: 'CONFLICT', statusCode: 409, message: 'Changed.' });
    let refused = (_: object) => {};
    h.update.mockImplementationOnce(() => new Promise((_, reject) => { refused = reject; }));
    h.update.mockResolvedValue(stored);
    const reader = readCache();
    await renderWorkspace();
    let reloaded = (_: object) => {};
    h.get.mockImplementation(() => new Promise((resolve) => { reloaded = resolve; }));
    const asked = h.get.mock.calls.length;

    fireEvent.click(screen.getByRole('button', { name: 'Tick a connector' }));
    await waitFor(() => expect(h.get).toHaveBeenCalledTimes(asked + 1));
    // The save of this edit is still under way when the reload answers.
    fireEvent.click(screen.getByRole('button', { name: 'Untick a source' }));
    await waitFor(() => expect(h.update).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole('button', { name: 'Tick a connector' }));
    fireEvent.click(screen.getByRole('button', { name: 'Untick a source' }));
    await act(async () => reloaded(stored));
    expect(reader.result.current?.knowledgeScope?.records).toEqual(['hidden-b']);

    await act(async () => refused({ type: 'SERVER_ERROR', statusCode: 500, message: 'x' }));

    await waitFor(() => expect(h.update).toHaveBeenCalledTimes(3));
    expect(h.update.mock.calls[2][1].removeSources).toEqual(['hidden-a']);
  });

  it('shows what is saved now when an edit made while the reload was on its way fails', async () => {
    h.update.mockRejectedValueOnce({ type: 'CONFLICT', statusCode: 409, message: 'Changed.' });
    let failed = (_: object) => {};
    h.update.mockImplementationOnce(() => new Promise((_, reject) => { failed = reject; }));
    const reader = readCache();
    await renderWorkspace();
    let reloaded = (_: object) => {};
    h.get.mockImplementationOnce(() => new Promise((resolve) => { reloaded = resolve; }));
    h.get.mockResolvedValue({ ...PROJECT, tools: ['slack.send'] });
    const asked = h.get.mock.calls.length;

    fireEvent.click(screen.getByRole('button', { name: 'Add Jira' }));
    await waitFor(() => expect(h.get).toHaveBeenCalledTimes(asked + 1));
    fireEvent.click(screen.getByRole('button', { name: 'Add Jira' }));
    await waitFor(() => expect(h.update).toHaveBeenCalledTimes(2));
    await act(async () => reloaded({ ...PROJECT, tools: ['slack.send'] }));
    expect(reader.result.current?.tools).toEqual(['jira.search']);

    await act(async () => failed({ type: 'SERVER_ERROR', statusCode: 500, message: 'x' }));

    await waitFor(() => expect(reader.result.current?.tools).toEqual(['slack.send']));
  });

  it('keeps a rename saved while the reload was on its way, and shows the lists as they are saved now', async () => {
    h.update.mockRejectedValue({ type: 'CONFLICT', statusCode: 409, message: 'Changed.' });
    const reader = readCache();
    await renderWorkspace();
    let reloaded = (_: object) => {};
    h.get.mockImplementation(() => new Promise((resolve) => { reloaded = resolve; }));
    const asked = h.get.mock.calls.length;

    fireEvent.click(screen.getByRole('button', { name: 'Add Jira' }));
    await waitFor(() => expect(h.get).toHaveBeenCalledTimes(asked + 1));
    fireEvent.click(screen.getByRole('button', { name: 'Save rename' }));
    await act(async () => reloaded({ ...PROJECT, tools: ['slack.send'] }));

    expect(reader.result.current).toMatchObject({ name: 'Renamed plan', tools: ['slack.send'] });
  });

  describe('while a save of the other list is under way', () => {
    const refusal = { type: 'SERVER_ERROR', statusCode: 503, message: "Can't be checked right now." };
    const before = {
      ...PROJECT,
      tools: ['slack.send'],
      knowledgeScope: { apps: ['app-1'], kb: [], records: [] },
      appliedFilters: { apps: [], kb: [], records: [] },
    };
    const lists = {
      tools: { saves: 'Add Jira', refused: 'Tick a connector', saved: { ...before, tools: ['slack.send', 'jira.search'] } },
      sources: {
        saves: 'Tick a connector',
        refused: 'Add Jira',
        saved: { ...before, knowledgeScope: { apps: ['app-1', 'app-2'], kb: [], records: ['hidden-a', 'hidden-b'] } },
      },
    };
    type List = keyof typeof lists;
    const press = (name: string) => fireEvent.click(screen.getByRole('button', { name }));
    const listOf = (list: List, project?: object | null) => {
      const { tools, knowledgeScope } = (project ?? {}) as Partial<typeof before>;
      return list === 'tools' ? tools : knowledgeScope?.apps;
    };

    /** One list is being saved when a save of the other is refused, which asks for a reload that is still on its way. */
    const start = async (list: List) => {
      h.get.mockResolvedValue(before);
      const reader = readCache();
      await renderWorkspace();
      const answers = { save: (_: object) => {}, reload: (_: object) => {} };
      h.update.mockImplementationOnce(() => new Promise((resolve) => { answers.save = resolve; }));
      h.update.mockRejectedValueOnce(refusal);
      const asked = h.get.mock.calls.length;
      h.get.mockImplementation(() => new Promise((resolve) => { answers.reload = resolve; }));
      press(lists[list].saves);
      press(lists[list].refused);
      await waitFor(() => expect(h.get).toHaveBeenCalledTimes(asked + 1));
      return { reader, answers };
    };

    it.each(['tools', 'sources'] as const)('a reload from before the save does not bring the older %s back', async (list) => {
      const { reader, answers } = await start(list);
      const { saved } = lists[list];

      await act(async () => answers.save(saved));
      await act(async () => answers.reload(before));

      expect(listOf(list, reader.result.current)).toEqual(listOf(list, saved));
    });

    it.each(['tools', 'sources'] as const)('a reload that answers before the save leaves the %s as chosen', async (list) => {
      const { reader, answers } = await start(list);
      const { saved } = lists[list];

      await act(async () => answers.reload(before));
      expect(listOf(list, reader.result.current)).toEqual(listOf(list, saved));
      await act(async () => answers.save(saved));

      expect(listOf(list, reader.result.current)).toEqual(listOf(list, saved));
    });

    it('the next edit is built on the saved list, and the refused list is still reloaded', async () => {
      const { reader, answers } = await start('tools');
      await act(async () => answers.save(lists.tools.saved));
      await act(async () => answers.reload({ ...before, knowledgeScope: { apps: ['app-now'], kb: [], records: [] } }));
      expect(reader.result.current?.knowledgeScope?.apps).toEqual(['app-now']);

      h.update.mockResolvedValue(lists.tools.saved);
      press('Untick a tool');

      await waitFor(() => expect(h.update).toHaveBeenLastCalledWith('p1', { tools: ['slack.send', 'jira.search'] }));
    });
  });

  it('keeps instructions saved while the reload was on its way, and still shows the reloaded lists', async () => {
    const reader = readCache();
    await renderWorkspace();
    h.update.mockRejectedValueOnce({ type: 'CONFLICT', statusCode: 409, message: 'Changed.' });
    h.update.mockResolvedValueOnce({ ...PROJECT, instructions: 'Answer in French.' });
    let reloaded = (_: object) => {};
    const asked = h.get.mock.calls.length;
    h.get.mockImplementation(() => new Promise((resolve) => { reloaded = resolve; }));
    fireEvent.click(screen.getByRole('button', { name: 'Add Jira' }));
    await waitFor(() => expect(h.get).toHaveBeenCalledTimes(asked + 1));

    fireEvent.click(screen.getByRole('button', { name: 'Save instructions' }));
    await waitFor(() => expect(reader.result.current?.instructions).toBe('Answer in French.'));
    await act(async () =>
      reloaded({ ...PROJECT, tools: ['slack.send'], knowledgeScope: { apps: ['app-now'], kb: [] }, appliedFilters: { apps: [], kb: [] } }),
    );

    expect(reader.result.current).toMatchObject({
      instructions: 'Answer in French.',
      tools: ['slack.send'],
      knowledgeScope: { apps: ['app-now'] },
    });
  });

  it('editing starts from the instructions somebody else saved since the page opened', async () => {
    const reader = readCache();
    await renderWorkspace();
    h.update.mockRejectedValueOnce({ type: 'CONFLICT', statusCode: 409, message: 'Changed.' });
    h.get.mockResolvedValue({ ...PROJECT, instructions: 'Answer in German.' });
    fireEvent.click(screen.getByRole('button', { name: 'Add Jira' }));
    await waitFor(() => expect(reader.result.current?.instructions).toBe('Answer in German.'));

    h.update.mockResolvedValue({ ...PROJECT, instructions: 'Answer in German.' });
    fireEvent.click(screen.getByRole('button', { name: 'Edit instructions' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save instructions' }));

    await waitFor(() => expect(h.update).toHaveBeenLastCalledWith('p1', { instructions: 'Answer in German.' }));
  });

  it('starts an edit of the instructions from the reloaded ones', async () => {
    h.update.mockRejectedValue({ type: 'CONFLICT', statusCode: 409, message: 'Changed.' });
    const reader = readCache();
    await renderWorkspace();
    h.get.mockResolvedValue({ ...PROJECT, instructions: 'Answer in French.' });
    fireEvent.click(screen.getByRole('button', { name: 'Add Jira' }));
    await waitFor(() => expect(reader.result.current?.instructions).toBe('Answer in French.'));

    fireEvent.click(screen.getByRole('button', { name: 'Edit instructions' }));

    expect(screen.getByText('Draft: Answer in French.')).toBeTruthy();
  });

  it('of two reloads the one asked for last stays, whichever answers first', async () => {
    const reader = readCache();
    await renderWorkspace();
    h.update.mockRejectedValue({ type: 'CONFLICT', statusCode: 409, message: 'Changed.' });
    const reloads: ((project: object) => void)[] = [];
    const asked = h.get.mock.calls.length;
    h.get.mockImplementation(() => new Promise((resolve) => { reloads.push(resolve); }));
    fireEvent.click(screen.getByRole('button', { name: 'Add Jira' }));
    await waitFor(() => expect(h.get).toHaveBeenCalledTimes(asked + 1));
    fireEvent.click(screen.getByRole('button', { name: 'Tick a connector' }));
    await waitFor(() => expect(h.get).toHaveBeenCalledTimes(asked + 2));

    await act(async () => reloads[1]({ ...PROJECT, tools: ['newer'] }));
    await act(async () => reloads[0]({ ...PROJECT, tools: ['older'] }));

    expect(reader.result.current?.tools).toEqual(['newer']);
  });

  it("says what failed and why, keeping the server's reason and reference", async () => {
    useToastStore.getState().clearAll();
    h.update.mockRejectedValue({
      type: 'VALIDATION_ERROR',
      statusCode: 400,
      message: 'Jira is not connected for this organization',
      requestId: 'req-6',
    });
    await renderWorkspace();

    fireEvent.click(screen.getByRole('button', { name: 'Add Jira' }));

    await waitFor(() =>
      expect(useToastStore.getState().toasts.map((t) => [t.variant, t.title, t.description])).toEqual([
        ['error', 'Failed to update tools', 'Jira is not connected for this organization. Reference: req-6'],
      ]),
    );
  });
});

describe('a project the person cannot open', () => {
  const refusal = (statusCode: number) => ({
    type: statusCode === 404 ? 'NOT_FOUND' : statusCode === 403 ? 'AUTHORIZATION_ERROR' : 'SERVER_ERROR',
    statusCode,
    message: 'Project not found',
    requestId: 'req-9',
  });
  type Quiet = { suppressErrorToast?: (error: unknown) => boolean };

  it.each([403, 404])('%i: one calm page that names nothing of it, with a way to the projects, and no toast', async (statusCode) => {
    h.get.mockRejectedValue(refusal(statusCode));
    h.listConversations.mockRejectedValue(refusal(statusCode));
    render(<Theme><ProjectWorkspaceRedesigned projectId="p1" /></Theme>);

    expect(await screen.findByText("This project isn't available to you")).toBeTruthy();
    expect(screen.getByText('It may have been deleted, or you may not have access.')).toBeTruthy();
    expect(screen.getByText('All projects')).toBeTruthy();
    expect(screen.queryByText('Failed to load this project')).toBeNull();
    // The API client's own "Not found / Reference" toast is off for this answer.
    expect((h.get.mock.calls[0][1] as Quiet).suppressErrorToast?.(refusal(statusCode))).toBe(true);
    expect((h.listConversations.mock.calls[0][2] as Quiet).suppressErrorToast?.(refusal(statusCode))).toBe(true);
  });

  it('a server failure still says it failed, and keeps the toast', async () => {
    h.get.mockRejectedValue(refusal(500));
    render(<Theme><ProjectWorkspaceRedesigned projectId="p1" /></Theme>);

    expect(await screen.findByText('Failed to load this project')).toBeTruthy();
    expect(screen.queryByText("This project isn't available to you")).toBeNull();
    expect((h.get.mock.calls[0][1] as Quiet).suppressErrorToast?.(refusal(500))).toBe(false);
  });
});
