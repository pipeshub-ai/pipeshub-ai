import { describe, it, expect, vi } from 'vitest';

// The store reads the main chat's capabilities when it is created, so they are saved before it is imported.
vi.hoisted(() => {
  window.localStorage.setItem(
    'pipeshub-agent-capabilities',
    JSON.stringify({ internalSearch: true, webSearch: true, actions: false, mcpServers: 'off' }),
  );
  window.localStorage.setItem('pipeshub-agent-capabilities:agent-old', JSON.stringify({ internalSearch: true, webSearch: false }));
});

import { useChatStore } from '../store';

describe('the Actions and MCP servers choices are kept like the search switches', () => {
  it('loads a saved choice for the main chat, and ignores a value that is not a switch', () => {
    expect(useChatStore.getState().settings.agentCapabilities).toStrictEqual({
      internalSearch: true,
      webSearch: true,
      actions: false,
    });
  });

  it('reads a choice saved before the switches existed as on, and saves a new one per agent', () => {
    useChatStore.getState().setScopedAgentCapabilities('agent-old', { mcpServers: false });
    expect(useChatStore.getState().scopedAgentCapabilities['agent-old']).toStrictEqual({
      internalSearch: true,
      webSearch: false,
      mcpServers: false,
    });
    const stored = JSON.parse(window.localStorage.getItem('pipeshub-agent-capabilities:agent-old') ?? '{}');
    expect(stored).toStrictEqual({ internalSearch: true, webSearch: false, mcpServers: false });
  });
});
