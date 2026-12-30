/**
 * A project member is never shown the name of a project source they can't open, at any moment. The server leaves the
 * name out of the project for them (an empty name, with `unavailable` when it checked); the page then shows "A source
 * you can't open" at once, and never a name it knew from elsewhere (an older answer, another page): until a source's
 * own lookup places it, a source sent without a name is "Loading…". "Q4 Launch" lists Launch Notes, which Chen can
 * open, and Board Only, which he can't.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, renderHook, screen, fireEvent } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import i18n from '@/lib/__tests__/test-i18n';
import type { ProjectDetail } from '@/chat/project-types';

const toolsetsApi = vi.hoisted(() => ({ getAllMyToolsets: vi.fn() }));
const mcpApi = vi.hoisted(() => ({ getMyMcpServers: vi.fn() }));
const hub = vi.hoisted(() => ({ getNodeChildren: vi.fn(), searchNodes: vi.fn() }));
vi.mock('@/app/(main)/toolsets/api', () => ({ ToolsetsApi: toolsetsApi, MAX_TOOLSETS_LIST_LIMIT: 200 }));
vi.mock('@/app/(main)/workspace/mcp-servers/api', () => ({ McpServersApi: mcpApi }));
vi.mock('@/app/(main)/knowledge-base/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/knowledge-base/api')>()),
  KnowledgeHubApi: hub,
}));
vi.mock('@/app/components/theme-provider', () => ({ useThemeAppearance: () => ({ appearance: 'light' }) }));

import { useChatStore } from '@/chat/store';
import { useAuthStore } from '@/config';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { clearSessionCache } from '@/lib/api/session-cache';
import { useProjectScopeHydration } from '../hooks/use-project-scope-hydration';
import { sourceDisplayName } from '../utils/source-display-name';
import { AgentScopedResourcesPanel } from '../components/chat-panel/expansion-panels/agent-scoped-resources-panel';

let n = 0;
let ids: { notes: string; board: string };

async function settle(ms = 20) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

/** What a person or a screen reader is given: the text, and every aria-label, title and alt. */
const shown = () =>
  [
    document.body.innerHTML,
    ...[...document.querySelectorAll('[aria-label],[title],[alt]')].flatMap((el) =>
      ['aria-label', 'title', 'alt'].map((a) => el.getAttribute(a) ?? '')
    ),
  ].join('\n');

/** The chip's text, as the composer names a source (`chat-input.tsx`). */
const chip = (id: string) => {
  const s = useChatStore.getState();
  return sourceDisplayName(i18n.t.bind(i18n), s.collectionNamesCache[id] || s.collectionMetaCache[id]?.name, s.collectionMetaCache[id]);
};

/** The project as the server sends it to Chen; `board` is how Board Only comes. */
const projectFor = (board: Record<string, unknown>) =>
  ({
    _id: `p-${n}`,
    knowledgeScope: { apps: [], kb: [ids.notes, ids.board] },
    appliedFilters: {
      apps: [],
      kb: [
        { id: ids.notes, name: 'Launch Notes', nodeType: 'app', connector: 'KB' },
        { id: ids.board, nodeType: 'app', connector: 'KB', ...board },
      ],
    },
    tools: [],
  }) as unknown as ProjectDetail;

beforeEach(() => {
  vi.useFakeTimers();
  clearSessionCache();
  n += 1;
  ids = { notes: `kb-notes-${n}`, board: `kb-board-${n}` };
  // Names known from before: an older answer, or the page of someone who could open it.
  useChatStore.setState({
    collectionMetaCache: { [ids.board]: { name: 'Board Only', nodeType: 'app', connector: 'KB' } },
    collectionNamesCache: { [ids.board]: 'Board Only' },
    projectScope: null,
    projectKnowledgeScope: null,
  });
  toolsetsApi.getAllMyToolsets.mockReset().mockResolvedValue({ toolsets: [] });
  mcpApi.getMyMcpServers.mockReset().mockResolvedValue({ instances: [] });
  hub.getNodeChildren.mockReset().mockImplementation(() => new Promise(() => {}));
  hub.searchNodes.mockReset().mockImplementation(() => new Promise(() => {}));
  useFeatureFlagsStore.setState({ flags: { ENABLE_MCP: true } });
  useAuthStore.setState({ accessToken: 'a', isAuthenticated: true });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('a project source the server says the person cannot open', () => {
  it('is "A source you can\'t open" from the first render, in the chip and the panel, and its old name is gone', async () => {
    const project = projectFor({ name: '', unavailable: true });
    renderHook(() => useProjectScopeHydration(project));
    // Before any lookup answers (they never do here).
    const s = useChatStore.getState();
    expect(s.collectionMetaCache[ids.board]).toMatchObject({ name: '', unavailable: true });
    expect(s.collectionNamesCache[ids.board]).toBeUndefined();
    expect(s.projectScope?.knowledgeCollectionRows.find((r) => r.id === ids.board)).toMatchObject({ name: '', unavailable: true });
    expect(chip(ids.board)).toBe("A source you can't open");
    expect(chip(ids.notes)).toBe('Launch Notes');

    render(
      <Theme>
        <AgentScopedResourcesPanel scope="project" />
      </Theme>
    );
    fireEvent.click(screen.getByRole('tab', { name: /collections/i }));
    const page = shown();
    expect(page).toContain('Launch Notes');
    expect(page.split("A source you can't open").length - 1).toBeGreaterThanOrEqual(1);
    expect(page).not.toContain('Board Only');
    // It is not looked up on load: the server already said.
    expect(hub.getNodeChildren.mock.calls.map(([, id]) => id)).not.toContain(ids.board);
  });

  it('stays closed when the project is sent again, whatever a lookup placed for it before', async () => {
    useChatStore.setState({
      collectionMetaCache: { [ids.board]: { name: 'Board Only', nodeType: 'app', connector: 'KB', ancestorIds: [] } },
    });
    const { rerender } = renderHook(({ p }) => useProjectScopeHydration(p), {
      initialProps: { p: projectFor({ name: '', unavailable: true }) },
    });
    rerender({ p: projectFor({ name: '', unavailable: true }) });
    await settle();
    expect(chip(ids.board)).toBe("A source you can't open");
    expect(JSON.stringify(useChatStore.getState().projectScope)).not.toContain('Board Only');
  });
});

describe('a project source sent without a name because the check could not answer', () => {
  it('is "Loading…" while its lookup is out, never a name known from elsewhere, then what the lookup says', async () => {
    let refuse: (reason: unknown) => void = () => {};
    hub.getNodeChildren.mockImplementation((_t: string, id: string) =>
      id === ids.board ? new Promise((_r, reject) => (refuse = reject)) : new Promise(() => {})
    );
    const project = projectFor({ name: '' });
    renderHook(() => useProjectScopeHydration(project));
    await settle();
    expect(chip(ids.board)).toBe('Loading…');
    expect(useChatStore.getState().collectionNamesCache[ids.board]).toBeUndefined();
    expect(JSON.stringify(useChatStore.getState().projectScope)).not.toContain('Board Only');
    // Its lookup is asked at once.
    expect(hub.getNodeChildren.mock.calls.map(([, id]) => id)).toContain(ids.board);
    await act(async () => {
      refuse({ statusCode: 403 });
      await vi.advanceTimersByTimeAsync(20);
    });
    expect(chip(ids.board)).toBe("A source you can't open");
  });

  it('keeps a name its own lookup placed: that one was checked', async () => {
    useChatStore.setState({
      collectionMetaCache: { [ids.board]: { name: 'Board Only', nodeType: 'app', connector: 'KB', ancestorIds: [] } },
      collectionNamesCache: { [ids.board]: 'Board Only' },
    });
    const project = projectFor({ name: '' });
    renderHook(() => useProjectScopeHydration(project));
    await settle();
    expect(chip(ids.board)).toBe('Board Only');
  });
});

describe('the composer scope of a project source the server says is closed', () => {
  it('has no name in any row, whatever a lookup learnt for it, and says it is closed', async () => {
    const { buildProjectChatScope } = await import('../hooks/use-project-scope-hydration');
    const closed = (id: string, nodeType: string, connector: string) => ({ id, name: '', nodeType, connector, unavailable: true });
    const project = {
      id: 'p1',
      knowledgeScope: { apps: ['app-x'], kb: ['kb-board'], recordGroups: ['rg-x'], records: ['rec-x'] },
      appliedFilters: {
        apps: [closed('app-x', 'app', 'JIRA')],
        kb: [closed('kb-board', 'app', 'KB')],
        recordGroups: [closed('rg-x', 'recordGroup', 'DRIVE')],
        records: [closed('rec-x', 'record', 'KB')],
      },
    } as unknown as ProjectDetail;
    const learnt = { 'app-x': 'Old Jira', 'kb-board': 'Board Only', 'rg-x': 'Old drive', 'rec-x': 'Old record' };
    const scope = buildProjectChatScope(project, { toolGroups: [], mcpGroups: [] }, learnt);
    const rows = [
      ...scope.connectors.map((c) => ({ id: c.id, name: c.label, unavailable: c.unavailable })),
      ...scope.knowledgeCollectionRows.map((r) => ({ id: r.id, name: r.name, unavailable: r.unavailable })),
    ];
    expect(rows.map((r) => r.id).sort()).toEqual(['app-x', 'kb-board', 'rec-x', 'rg-x']);
    for (const row of rows) expect(row).toEqual({ id: row.id, name: '', unavailable: true });
    expect(JSON.stringify(scope)).not.toMatch(/Board Only|Old /);
  });
});
