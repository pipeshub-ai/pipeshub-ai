import React from 'react';
import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, screen, cleanup } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import type { FlowNodeData } from '../../types';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import enUS from '@/lib/i18n/locales/en-US.json';

const flow = vi.hoisted(() => ({
  nodes: [] as { id: string; data: unknown }[],
  edges: [] as { source: string; target: string; targetHandle?: string }[],
}));

vi.mock('react-i18next', () => ({
  initReactI18next: { type: '3rdParty', init: () => undefined },
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en-US' } }),
}));

vi.mock('@xyflow/react', () => ({
  Handle: ({ id }: { id?: string }) => <span data-testid={`handle-${id}`} />,
  Position: { Left: 'left', Right: 'right', Top: 'top', Bottom: 'bottom' },
  useReactFlow: () => ({ setNodes: vi.fn() }),
  useStore: (selector: (s: typeof flow) => unknown) => selector(flow),
  useNodeConnections: () => [],
}));

vi.mock('@/app/components/ui', () => ({
  ConnectorIcon: () => null,
}));

vi.mock('@/app/components/ui/themeable-asset-icon', () => ({
  ThemeableAssetIcon: () => null,
  themeableAssetIconPresets: { flowNodeHeader: {}, flowNodeWell: {} },
}));

vi.mock('@/app/(main)/workspace/ai-accounts/api', () => ({
  ModelAccountsApi: { codingEngine: vi.fn().mockResolvedValue({ engines: [] }) },
}));

import { AgentCoreNode } from '../agent-core-node';

const AGENT: FlowNodeData = {
  id: 'agent-core',
  type: 'agent-core',
  label: 'Agent',
  description: '',
  icon: 'smart_toy',
  category: 'agent',
  config: {},
  inputs: [],
  outputs: [],
  isConfigured: true,
};

const TOOLSET: FlowNodeData = {
  id: 'toolset-1',
  type: 'toolset-jira',
  label: 'Jira',
  description: '',
  icon: 'extension',
  category: 'tools',
  config: {},
  inputs: [],
  outputs: ['output'],
  isConfigured: true,
};

function renderCore() {
  return render(
    <Theme>
      <AgentCoreNode data={AGENT} selected={false} />
    </Theme>,
  );
}

describe('AgentCoreNode actions section', () => {
  beforeEach(() => {
    flow.nodes = [];
    flow.edges = [];
  });

  afterEach(() => {
    cleanup();
    useFeatureFlagsStore.setState({ flags: null });
  });

  it('has no section and no handle when actions are turned off and none are connected', () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_ACTIONS: false } });
    renderCore();
    expect(screen.queryByText('agentBuilder.toolsetsSection')).toBeNull();
    expect(screen.queryByTestId('handle-toolsets')).toBeNull();
  });

  it('stays, with its handle, for an agent that already has an action connected', () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_ACTIONS: false } });
    flow.nodes = [{ id: TOOLSET.id, data: TOOLSET }];
    flow.edges = [{ source: TOOLSET.id, target: AGENT.id, targetHandle: 'toolsets' }];
    renderCore();
    expect(screen.queryByText('agentBuilder.toolsetsSection')).not.toBeNull();
    expect(screen.queryByTestId('handle-toolsets')).not.toBeNull();
  });

  it('is shown, with its handle, when actions are on', () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_ACTIONS: true } });
    renderCore();
    expect(screen.queryByText('agentBuilder.toolsetsSection')).not.toBeNull();
    expect(screen.queryByTestId('handle-toolsets')).not.toBeNull();
  });

  it('is titled Actions, the name the rest of the product uses', () => {
    expect(enUS.agentBuilder.toolsetsSection).toBe('Actions');
    expect(enUS.agentBuilder.toolsetsSection).toBe(enUS.workspace.sidebar.nav.actions);
  });
});
