/** A save that changes something else sends each source's stored limit back as it was. */
import { describe, expect, it } from 'vitest';
import { renderHook } from '@testing-library/react';
import { extractAgentConfigFromFlow } from '../extract-agent-config';
import { useAgentBuilderReconstruction } from '../hooks/use-flow-reconstruction';
import type { AgentReconstructionSource } from '../types';

const STORED = {
  records: ['r1'],
  recordGroups: ['g1'],
  nodes: [{ id: 'g1', name: 'Plans', nodeType: 'recordGroup' }],
  paths: ['/a'],
};

function savedFilters(source: Record<string, unknown>): unknown[] {
  const agent = {
    _key: 'agent-1',
    name: 'Agent',
    description: '',
    startMessage: '',
    systemPrompt: '',
    models: [],
    toolsets: [],
    knowledge: [source],
    tools: [],
    kb: [],
    connectors: [],
  } as unknown as AgentReconstructionSource;
  const { result } = renderHook(() => useAgentBuilderReconstruction());
  const { nodes, edges } = result.current.reconstructFlowFromAgent(agent, [], [], []);
  const payload = extractAgentConfigFromFlow(
    'Renamed',
    nodes as Parameters<typeof extractAgentConfigFromFlow>[1],
    edges as Parameters<typeof extractAgentConfigFromFlow>[2],
    null,
    false
  );
  return (payload.knowledge ?? []).map((k) => (k as { filters: unknown }).filters);
}

describe('the stored limit of a source in the builder', () => {
  it.each(['KB', 'DRIVE'])('is sent back whole for a %s source', (type) => {
    expect(savedFilters({ connectorId: 'c1', type, name: 'Source', filters: JSON.stringify(STORED) })).toEqual([STORED]);
  });

  it("leaves out a collection's own id, which limits nothing", () => {
    expect(
      savedFilters({ connectorId: 'c1', type: 'KB', name: 'Source', filtersParsed: { recordGroups: ['c1'], records: [] } })
    ).toEqual([{ recordGroups: [], records: [] }]);
  });
});
