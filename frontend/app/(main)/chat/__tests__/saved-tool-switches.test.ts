import { describe, it, expect, vi } from 'vitest';

// The store reads the main chat's capabilities when it is created, so they are saved before it is imported.
vi.hoisted(() => {
  window.localStorage.setItem(
    'pipeshub-agent-capabilities',
    JSON.stringify({ internalSearch: true, webSearch: true, actions: false, mcpServers: false }),
  );
  window.localStorage.setItem('pipeshub-agent-capabilities:agent-old', JSON.stringify({ internalSearch: true, webSearch: false }));
  window.localStorage.setItem('pipeshub-agent-capabilities:agent-off', JSON.stringify({ internalSearch: true, webSearch: true, actions: false }));
  window.localStorage.setItem('pipeshub-agent-capabilities:agent-bad', JSON.stringify({ internalSearch: true, webSearch: true, actions: 'off' }));
});

import { useChatStore } from '../store';

describe('the Actions choice is kept like the search switches', () => {
  it('loads a saved choice for the main chat, and drops keys that are not switches', () => {
    expect(useChatStore.getState().settings.agentCapabilities).toStrictEqual({
      internalSearch: true,
      webSearch: true,
      actions: false,
    });
  });

  it('reads a choice saved before the switch existed as on, and saves a new one per agent', () => {
    useChatStore.getState().setScopedAgentCapabilities('agent-old', { actions: false });
    expect(useChatStore.getState().scopedAgentCapabilities['agent-old']).toStrictEqual({
      internalSearch: true,
      webSearch: false,
      actions: false,
    });
    const stored = JSON.parse(window.localStorage.getItem('pipeshub-agent-capabilities:agent-old') ?? '{}');
    expect(stored).toStrictEqual({ internalSearch: true, webSearch: false, actions: false });
  });

  it('restores an agent\'s saved choice after a reload, before anything is toggled', () => {
    expect(useChatStore.getState().scopedAgentCapabilities['agent-off']).toBeUndefined();
    useChatStore.getState().restoreScopedAgentCapabilities('agent-off');
    expect(useChatStore.getState().scopedAgentCapabilities['agent-off']).toStrictEqual({
      internalSearch: true,
      webSearch: true,
      actions: false,
    });
    useChatStore.getState().restoreScopedAgentCapabilities('agent-bad');
    expect(useChatStore.getState().scopedAgentCapabilities['agent-bad']).toStrictEqual({ internalSearch: true, webSearch: true });
  });

  it('does not overwrite a choice already made in this page', () => {
    useChatStore.getState().setScopedAgentCapabilities('agent-live', { actions: true });
    window.localStorage.setItem('pipeshub-agent-capabilities:agent-live', JSON.stringify({ internalSearch: true, webSearch: true, actions: false }));
    useChatStore.getState().restoreScopedAgentCapabilities('agent-live');
    expect(useChatStore.getState().scopedAgentCapabilities['agent-live']?.actions).toBe(true);
  });
});
