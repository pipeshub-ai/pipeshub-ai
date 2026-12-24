import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, renderHook } from '@testing-library/react';

const catalog = vi.hoisted(() => ({ use: vi.fn() }));
vi.mock('@/chat/hooks/use-project-scope-hydration', () => ({ useToolCatalog: catalog.use }));

import { projectCapabilitiesKey, useChatStore } from '@/chat/store';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useToolsOutsideFilters } from '../use-tools-outside-filters';

const NOTHING = { toolGroups: [], mcpGroups: [] };
const APP = { toolGroups: [{ toolsetSlug: 'jira', fullNames: ['jira.search'] }], mcpGroups: [] };
const SERVER = { toolGroups: [], mcpGroups: [{ toolsetSlug: 'docs', fullNames: ['mcp.docs.search'] }] };
const shown = (agentKey?: string) => renderHook(() => useToolsOutsideFilters(agentKey)).result.current;
const flags = (actions: boolean, mcp: boolean) =>
  useFeatureFlagsStore.setState({ flags: { ENABLE_ACTIONS: actions, ENABLE_MCP: mcp } } as never);
const mode = (queryMode: string, actions?: boolean) =>
  useChatStore.setState((s) => ({
    settings: { ...s.settings, queryMode, agentCapabilities: { ...s.settings.agentCapabilities, actions } } as never,
  }));

beforeEach(() => {
  useChatStore.getState().reset();
  flags(true, true);
  mode('agent', true);
  catalog.use.mockReset().mockReturnValue({ data: NOTHING });
});
afterEach(cleanup);

describe('useToolsOutsideFilters', () => {
  it('is on for the assistant with a connected app or an MCP server, and off with neither', () => {
    expect(shown()).toBe(false);
    for (const data of [APP, SERVER]) {
      catalog.use.mockReturnValue({ data });
      expect(shown()).toBe(true);
    }
  });

  it('is off, and asks for no catalog, when the question uses no tools', () => {
    catalog.use.mockReturnValue({ data: SERVER });
    mode('chat', true);
    expect(shown()).toBe(false);
    mode('agent', false);
    expect(shown()).toBe(false);
    expect(catalog.use.mock.calls.every(([, enabled]) => enabled === false)).toBe(true);
  });

  it('leaves out what is switched off for everyone', () => {
    catalog.use.mockReturnValue({ data: SERVER });
    flags(true, false);
    expect(shown()).toBe(false);
    catalog.use.mockReturnValue({ data: APP });
    flags(false, true);
    expect(shown()).toBe(false);
  });

  it("goes by the agent's own tools, web search aside", () => {
    catalog.use.mockReturnValue({ data: SERVER });
    useChatStore.setState({ agentChatToolGroups: [{ toolsetSlug: 'web_search', fullNames: ['web'] }], agentChatMcpGroups: [] } as never);
    expect(shown('agent-1')).toBe(false);
    useChatStore.setState({ agentChatMcpGroups: SERVER.mcpGroups } as never);
    expect(shown('agent-1')).toBe(true);
  });

  it('goes by the tools left on for the next question', () => {
    const both = { toolGroups: APP.toolGroups, mcpGroups: SERVER.mcpGroups };
    catalog.use.mockReturnValue({ data: both });
    useChatStore.setState({ agentChatToolGroups: both.toolGroups, agentChatMcpGroups: both.mcpGroups } as never);
    const pick = (tools: string[] | null) =>
      useChatStore.setState({ agentStreamTools: tools, universalAgentStreamTools: tools, projectStreamTools: tools });
    const expectShown = (on: boolean) => {
      expect(shown('agent-1')).toBe(on);
      expect(shown()).toBe(on);
      useChatStore.setState({ projectScope: { projectId: 'p1', ...both } } as never);
      expect(shown()).toBe(on);
      useChatStore.setState({ projectScope: null });
    };
    pick([]);
    expectShown(false);
    pick(['mcp.docs.search']);
    expectShown(true);
    flags(true, false);
    expectShown(false);
    pick(null);
    expectShown(true);
  });

  it("goes by the project's own tools, and its own Actions switch", () => {
    catalog.use.mockReturnValue({ data: SERVER });
    useChatStore.setState({ projectScope: { projectId: 'p1', ...NOTHING } } as never);
    expect(shown()).toBe(false);
    useChatStore.setState({ projectScope: { projectId: 'p1', ...APP } } as never);
    expect(shown()).toBe(true);
    useChatStore.setState({ scopedAgentCapabilities: { [projectCapabilitiesKey('p1')]: { actions: false } } } as never);
    expect(shown()).toBe(false);
  });
});
