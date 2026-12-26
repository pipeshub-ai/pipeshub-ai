/**
 * A project saved through the API may list its sources by id only (no `appliedFilters`). Their names come from the
 * same place lookup the @ menu uses, so the composer and the @ menu show and find real names, never ids; a source
 * the person can't open gets no name. The tool catalog landing between those lookups changes nothing.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, renderHook } from '@testing-library/react';
import type { ProjectDetail } from '@/chat/project-types';

const toolsetsApi = vi.hoisted(() => ({ getAllMyToolsets: vi.fn() }));
const mcpApi = vi.hoisted(() => ({ getMyMcpServers: vi.fn() }));
const hub = vi.hoisted(() => ({ getNodeChildren: vi.fn() }));
vi.mock('@/app/(main)/toolsets/api', () => ({ ToolsetsApi: toolsetsApi, MAX_TOOLSETS_LIST_LIMIT: 200 }));
vi.mock('@/app/(main)/workspace/mcp-servers/api', () => ({ McpServersApi: mcpApi }));
vi.mock('@/app/(main)/knowledge-base/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/knowledge-base/api')>()),
  KnowledgeHubApi: hub,
}));

import { useChatStore } from '@/chat/store';
import { useAuthStore } from '@/config';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { clearSessionCache } from '@/lib/api/session-cache';
import { useProjectScopeHydration } from '../use-project-scope-hydration';
import { ProjectApi } from '@/chat/project-api';
import { apiClient } from '@/lib/api';

let n = 0;
async function settle(ms = 20) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  clearSessionCache();
  n += 1;
  useChatStore.setState({ collectionMetaCache: {}, collectionNamesCache: {}, projectScope: null });
  toolsetsApi.getAllMyToolsets.mockReset().mockResolvedValue({ toolsets: [] });
  mcpApi.getMyMcpServers.mockReset().mockResolvedValue({ instances: [] });
  hub.getNodeChildren.mockReset();
  useFeatureFlagsStore.setState({ flags: { ENABLE_MCP: true } });
  useAuthStore.setState({ accessToken: 'a', isAuthenticated: true });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('useProjectScopeHydration: sources saved without a name', () => {
  it('names them from their place lookup, and names none the person cannot open', async () => {
    const [q4, team, locked, folder] = ['q4', 'team', 'locked', 'folder'].map((key) => `${key}-${n}`);
    const readable: Record<string, string> = { [q4]: 'q4.rep', [team]: 'team_docs', [folder]: 'Specs folder' };
    hub.getNodeChildren.mockImplementation((_type: string, id: string) =>
      id in readable
        ? Promise.resolve({ items: [], pagination: {}, breadcrumbs: [{ id, name: readable[id], nodeType: 'app' }] })
        : Promise.reject({ statusCode: 403 })
    );
    const project = { _id: `p-${n}`, knowledgeScope: { apps: [], kb: [q4, team, locked], records: [folder] }, tools: [] } as unknown as ProjectDetail;
    renderHook(() => useProjectScopeHydration(project));
    await settle();
    await settle();

    const s = useChatStore.getState();
    expect(s.projectScope?.knowledgeCollectionRows.map((r) => [r.id, r.name])).toEqual([
      [q4, 'q4.rep'],
      [team, 'team_docs'],
      [locked, ''],
    ]);
    expect(s.projectScope?.connectors.map((c) => [c.id, c.label])).toEqual([[folder, 'Specs folder']]);
    // The chips read these caches: real names, and nothing at all for the source that can't be opened.
    expect(s.collectionNamesCache[q4]).toBe('q4.rep');
    expect(s.collectionNamesCache[team]).toBe('team_docs');
    expect(s.collectionNamesCache[locked]).toBeUndefined();
    expect(s.collectionMetaCache[locked]).toMatchObject({ name: '', unavailable: true });
    // Asked by the type its lookup needs, once each.
    expect(hub.getNodeChildren.mock.calls.map(([type, id]) => [type, id])).toEqual([
      ['app', q4],
      ['app', team],
      ['app', locked],
      ['folder', folder],
    ]);
    // No id is ever used as a name.
    const names = [
      ...(s.projectScope?.knowledgeCollectionRows ?? []).map((r) => r.name),
      ...(s.projectScope?.connectors ?? []).map((c) => c.label),
      ...Object.values(s.collectionNamesCache),
      ...[q4, team, locked, folder].map((id) => s.collectionMetaCache[id]?.name),
    ];
    for (const id of [q4, team, locked, folder]) expect(names).not.toContain(id);
  });

  it('asks nothing for a project that saved its names', async () => {
    const project = {
      _id: `p-${n}`,
      knowledgeScope: { apps: [], kb: ['kb-1'] },
      appliedFilters: { apps: [], kb: [{ id: 'kb-1', name: 'Specs', nodeType: 'app', connector: 'KB' }] },
      tools: [],
    } as unknown as ProjectDetail;
    renderHook(() => useProjectScopeHydration(project));
    await settle();
    expect(hub.getNodeChildren).not.toHaveBeenCalled();
    expect(useChatStore.getState().collectionNamesCache['kb-1']).toBe('Specs');
  });

  it('keeps each source placed when the tool catalog lands between the lookups', async () => {
    const ids = ['a', 'b', 'c', 'd'].map((key) => `${key}-${n}`);
    const answers = new Map<string, () => void>();
    hub.getNodeChildren.mockImplementation(
      (_type: string, id: string) =>
        new Promise((resolve) => answers.set(id, () => resolve({ items: [], pagination: {}, breadcrumbs: [{ id, name: `name ${id}`, nodeType: 'app' }] })))
    );
    let catalog!: (value: { toolsets: never[] }) => void;
    toolsetsApi.getAllMyToolsets.mockReturnValue(new Promise((resolve) => (catalog = resolve)));
    const project = { _id: `p-${n}`, knowledgeScope: { apps: [], kb: ids }, tools: [] } as unknown as ProjectDetail;
    renderHook(() => useProjectScopeHydration(project));
    await settle();
    answers.get(ids[0])?.();
    answers.get(ids[1])?.();
    await settle();
    catalog({ toolsets: [] });
    await settle();
    answers.get(ids[2])?.();
    answers.get(ids[3])?.();
    await settle();
    await settle();
    const meta = useChatStore.getState().collectionMetaCache;
    for (const id of ids) expect(meta[id]).toMatchObject({ name: `name ${id}`, ancestorIds: [] });
    expect(hub.getNodeChildren).toHaveBeenCalledTimes(4);
  });
});

describe('useProjectScopeHydration: a source named earlier that the person cannot open now', () => {
  const rowName = (id: string) => useChatStore.getState().projectScope?.knowledgeCollectionRows.find((r) => r.id === id)?.name;

  it('drops a name seen earlier once the lookup is refused, everywhere the chips read it', async () => {
    const id = `seen-${n}`;
    // Browsed before access was taken away: named, not placed.
    useChatStore.setState({ collectionMetaCache: { [id]: { name: 'Secret plan', nodeType: 'recordGroup', connector: 'KB' } } });
    hub.getNodeChildren.mockRejectedValue({ statusCode: 403 });
    const project = { _id: `p-${n}`, knowledgeScope: { apps: [], kb: [id] }, tools: [] } as unknown as ProjectDetail;
    renderHook(() => useProjectScopeHydration(project));
    await settle();
    await settle();
    const s = useChatStore.getState();
    expect(s.collectionMetaCache[id]).toMatchObject({ name: '', unavailable: true });
    expect(s.collectionMetaCache[id]?.refusedAt).toEqual(expect.any(Number));
    expect(s.collectionNamesCache[id]).toBeUndefined();
    expect(rowName(id)).toBe('');
    expect(JSON.stringify(s)).not.toContain('Secret plan');
  });

  it('names a row only from a lookup that placed it: a name known before is not used while the lookup runs', async () => {
    const id = `pending-${n}`;
    useChatStore.setState({ collectionMetaCache: { [id]: { name: 'Browsed earlier', nodeType: 'recordGroup', connector: 'KB' } } });
    let answer!: () => void;
    hub.getNodeChildren.mockReturnValue(
      new Promise((resolve) => (answer = () => resolve({ items: [], pagination: {}, breadcrumbs: [{ id, name: 'Placed name', nodeType: 'recordGroup' }] })))
    );
    const project = { _id: `p-${n}`, knowledgeScope: { apps: [], kb: [id] }, tools: [] } as unknown as ProjectDetail;
    renderHook(() => useProjectScopeHydration(project));
    await settle();
    expect(rowName(id)).toBe('');
    answer();
    await settle();
    await settle();
    // The name known before was never checked, so it is gone: the row takes the name the lookup itself answered.
    expect(rowName(id)).toBe('Placed name');
    expect(useChatStore.getState().collectionNamesCache[id]).not.toBe('Browsed earlier');
  });

  it('names no row from an entry that is placed and named but cannot be opened', async () => {
    const id = `marked-${n}`;
    // What a refusal for a source placed and named before leaves: no lookup is asked again for it.
    useChatStore.setState({
      collectionMetaCache: { [id]: { name: 'Old name', nodeType: 'recordGroup', connector: 'KB', ancestorIds: ['root'], unavailable: true } },
    });
    const project = { _id: `p-${n}`, knowledgeScope: { apps: [], kb: [id] }, tools: [] } as unknown as ProjectDetail;
    renderHook(() => useProjectScopeHydration(project));
    await settle();
    expect(hub.getNodeChildren).not.toHaveBeenCalled();
    expect(rowName(id)).toBe('');
  });
});

describe('useProjectScopeHydration: a source refused before that the project now names', () => {
  const projectNaming = (id: string) =>
    ({
      _id: `p-${n}`,
      knowledgeScope: { apps: [], kb: [id] },
      appliedFilters: { apps: [], kb: [{ id, name: 'Launch Notes', nodeType: 'app', connector: 'KB' }] },
      tools: [],
    }) as unknown as ProjectDetail;
  /** The server's answer to a project read, `answer` deciding when it arrives. */
  function serverRead(detail: ProjectDetail, answer: Promise<void> = Promise.resolve()): Promise<ProjectDetail> {
    const get = vi.spyOn(apiClient, 'get').mockReturnValueOnce(answer.then(() => ({ data: { project: detail } })) as never);
    const read = ProjectApi.get(detail._id);
    get.mockRestore();
    return read;
  }
  /** What a refused place lookup leaves (the @ menu's own). */
  const refuse = (id: string) =>
    useChatStore.getState().setCollectionMetaCache({
      [id]: { name: '', nodeType: 'app', connector: 'KB', ancestorIds: [], unavailable: true, refusedAt: Date.now() },
    });
  const meta = (id: string) => useChatStore.getState().collectionMetaCache[id];

  it('a read started after the refusal, whose answer names it, lifts it', async () => {
    const id = `regained-${n}`;
    refuse(id);
    await settle();
    const answer = await serverRead(projectNaming(id));
    renderHook(() => useProjectScopeHydration(answer));
    await settle();
    expect(meta(id)?.unavailable).toBeFalsy();
    expect(meta(id)?.name).toBe('Launch Notes');
    expect(useChatStore.getState().collectionNamesCache[id]).toBe('Launch Notes');
  });

  it('neither that answer hydrated again nor a copy of it made on this screen lifts a refusal made after it', async () => {
    const id = `copied-${n}`;
    const answer = await serverRead(projectNaming(id));
    const view = renderHook(({ project }) => useProjectScopeHydration(project), { initialProps: { project: answer } });
    await settle();
    refuse(id);
    await settle();
    expect(meta(id)?.unavailable).toBe(true);
    // A tool toggled on this screen: a new object holding the old answer's sources.
    view.rerender({ project: { ...answer, tools: ['t'] } });
    await settle();
    expect(meta(id)?.unavailable).toBe(true);
  });

  it('a read started before the refusal that answers after it does not lift it', async () => {
    const id = `overtaken-${n}`;
    let arrive!: () => void;
    const pending = serverRead(projectNaming(id), new Promise<void>((resolve) => (arrive = resolve)));
    await settle();
    refuse(id);
    await settle();
    arrive();
    const answer = await pending;
    renderHook(() => useProjectScopeHydration(answer));
    await settle();
    expect(meta(id)?.unavailable).toBe(true);
  });

  /** A project answer that says the person can't open `id`. */
  const projectRefusing = (id: string) =>
    ({
      _id: `p-${n}`,
      knowledgeScope: { apps: [], kb: [id] },
      appliedFilters: { apps: [], kb: [{ id, name: '', nodeType: 'app', connector: 'KB', unavailable: true }] },
      tools: [],
    }) as unknown as ProjectDetail;

  it('an older refusing answer hydrated again dates its refusal from its own read, so a newer read naming it lifts it', async () => {
    const id = `replayed-${n}`;
    const older = await serverRead(projectRefusing(id));
    renderHook(() => useProjectScopeHydration(older));
    await settle();
    let arrive!: () => void;
    const newer = serverRead(projectNaming(id), new Promise<void>((resolve) => (arrive = resolve)));
    await settle();
    // The older answer hydrated again (another composer of the project mounts) while the newer read runs.
    renderHook(() => useProjectScopeHydration(older));
    await settle();
    expect(meta(id)?.unavailable).toBe(true);
    arrive();
    const answer = await newer;
    renderHook(() => useProjectScopeHydration(answer));
    await settle();
    expect(meta(id)?.unavailable).toBeFalsy();
    expect(meta(id)?.name).toBe('Launch Notes');
  });

  it('an older refusing answer hydrated again keeps the time of a newer refusal, so a read started before that does not lift it', async () => {
    const id = `replayed-overtaken-${n}`;
    const older = await serverRead(projectRefusing(id));
    renderHook(() => useProjectScopeHydration(older));
    await settle();
    let arrive!: () => void;
    const newer = serverRead(projectNaming(id), new Promise<void>((resolve) => (arrive = resolve)));
    await settle();
    refuse(id);
    await settle();
    renderHook(() => useProjectScopeHydration(older));
    await settle();
    arrive();
    const answer = await newer;
    renderHook(() => useProjectScopeHydration(answer));
    await settle();
    expect(meta(id)?.unavailable).toBe(true);
  });
});
