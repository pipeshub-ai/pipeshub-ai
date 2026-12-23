import type { Edge, Node } from '@xyflow/react';
import type { TFunction } from 'i18next';
import { describe, it, expect, vi } from 'vitest';
import type { BuilderSidebarToolset } from '@/app/(main)/toolsets/api';
import { mapToSidebar, toolPeopleClass, ToolsetsApi } from '@/app/(main)/toolsets/api';
import { apiClient } from '@/lib/api';
import { handleFlowCanvasDrop } from '../components/canvas-drop-handler';
import { buildToolsetDragPayload, toolsetDropSelection } from '../sidebar-toolset-utils';
import type { FlowNodeData } from '../types';

vi.mock('@/lib/api', () => ({
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

function drop(nodes: Node<FlowNodeData>[], payload: Record<string, string>): Node<FlowNodeData>[] {
  let next = nodes;
  handleFlowCanvasDrop(
    {
      preventDefault: () => {},
      dataTransfer: { getData: (key: string) => payload[key] ?? '' },
    } as unknown as React.DragEvent,
    {
      flowPointer: { x: 0, y: 0 },
      nodes,
      setNodes: (update) => {
        next = typeof update === 'function' ? update(next) : update;
      },
      setEdges: (() => {}) as React.Dispatch<React.SetStateAction<Edge[]>>,
      nodeTemplates: [],
      configuredConnectors: [],
      activeAgentConnectors: [],
      readOnly: false,
      t: ((key: string) => key) as unknown as TFunction,
      onError: () => {},
    },
  );
  return next;
}

const selectedOn = (nodes: Node<FlowNodeData>[]) =>
  nodes.flatMap((n) => ((n.data.config as { selectedTools?: string[] } | undefined)?.selectedTools ?? []));

function slack(): BuilderSidebarToolset {
  return mapToSidebar({
    toolsetType: 'slack',
    instanceId: 'inst-1',
    isConfigured: true,
    isAuthenticated: true,
    tools: [
      { name: 'send_message', fullName: 'slack.send_message', tags: [{ key: 'effect', value: 'write' }] },
      { name: 'resolve_user', fullName: 'slack.resolve_user', tags: [{ key: 'people', value: 'resolve' }] },
      { name: 'get_users_list', fullName: 'slack.get_users_list', tags: [{ key: 'people', value: 'enumerate' }] },
    ],
  });
}

describe('tools that list people', () => {
  it('reads the class a tool declares in its tags', () => {
    expect(toolPeopleClass([{ key: 'people', value: 'enumerate' }])).toBe('enumerate');
    expect(toolPeopleClass([{ key: 'people', value: 'resolve' }])).toBe('resolve');
    expect(toolPeopleClass([{ key: 'people', value: 'everyone' }])).toBeUndefined();
    expect(toolPeopleClass(undefined)).toBeUndefined();
    expect(slack().tools.map((t) => t.people)).toEqual([undefined, 'resolve', 'enumerate']);
  });

  it('leaves them out of a whole-toolset drop on a service account agent', () => {
    expect(toolsetDropSelection(slack(), true)).toEqual(['send_message', 'resolve_user']);
    const payload = buildToolsetDragPayload(slack(), { serviceAccount: true });
    expect(JSON.parse(payload.selectedTools)).toEqual(['send_message', 'resolve_user']);
    // Still offered to pick one at a time.
    expect(JSON.parse(payload.allTools).map((t: { toolName: string }) => t.toolName)).toContain('get_users_list');
  });

  it('reads the tags the toolset list answers with', () => {
    // The row shape the list routes return (`_tool_row`): tags as key/value objects.
    const row = mapToSidebar({
      toolsetType: 'slack',
      tools: [{ name: 'get_users_list', fullName: 'slack.get_users_list', description: '', tags: [{ key: 'people', value: 'enumerate' }] }],
    });
    expect(row.tools[0].people).toBe('enumerate');
  });

  it("keeps the tags of an agent's toolset list response through to the sidebar", async () => {
    // As GET /api/v1/toolsets/agents/{agentKey} answers: each tool row from `_tool_row`, tags as key/value objects.
    vi.mocked(apiClient.get).mockResolvedValueOnce({
      data: {
        toolsets: [
          {
            toolsetType: 'slack',
            instanceId: 'inst-1',
            isConfigured: true,
            isAuthenticated: true,
            tools: [
              { name: 'send_message', fullName: 'slack.send_message', description: '', tags: [{ key: 'effect', value: 'write' }] },
              { name: 'get_users_list', fullName: 'slack.get_users_list', description: '', tags: [{ key: 'people', value: 'enumerate' }] },
            ],
          },
        ],
        pagination: { page: 1, limit: 20, total: 1, totalPages: 1, hasNext: false, hasPrev: false },
      },
    });
    const { toolsets } = await ToolsetsApi.getAgentToolsets('agent-1', {});
    expect(toolsets[0].tools.map((t) => t.people)).toEqual([undefined, 'enumerate']);
    expect(toolsetDropSelection(toolsets[0], true)).toEqual(['send_message']);
  });

  it('leaves them out when the drop merges into a node already on the canvas', () => {
    const one: BuilderSidebarToolset = { ...slack(), tools: slack().tools.filter((t) => t.name === 'send_message') };
    const first = drop([], buildToolsetDragPayload(one, { serviceAccount: true }));
    const merged = drop(first, buildToolsetDragPayload(slack(), { serviceAccount: true }));
    expect(selectedOn(merged)).toEqual(['send_message', 'resolve_user']);
  });

  it('adds every tool on any other agent', () => {
    expect(JSON.parse(buildToolsetDragPayload(slack()).selectedTools)).toEqual([
      'send_message',
      'resolve_user',
      'get_users_list',
    ]);
  });
});
