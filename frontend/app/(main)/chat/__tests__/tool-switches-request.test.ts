/**
 * The "+" menu's Actions choice rides every message in `agentCapabilities`, for the assistant, an agent
 * and a project chat; with it off the server drops the agent's toolsets and MCP servers.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// See tool-approval-request.test.ts: runtime.ts pulls in modules that hydrate auth from localStorage.
vi.mock('@/lib/store/auth-store', () => ({
  useAuthStore: { getState: () => ({ isHydrated: true }) },
  hydrateAuthStore: vi.fn(),
  LOGIN_NAVIGATION_EVENT: 'pipeshub:request-login-navigation',
}));

vi.mock('@/lib/api', () => ({
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(), request: vi.fn() },
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  axiosFetcher: vi.fn(),
  publicFetcher: vi.fn(),
  configuredFetcher: vi.fn(),
  streamRequest: vi.fn(),
  createStreamController: vi.fn(),
  streamSSERequest: vi.fn(),
  processError: vi.fn(),
  ErrorType: {},
  isProcessedError: vi.fn(() => false),
  isRequestCancelledError: vi.fn(() => false),
  isSearchNoAccessibleDocumentsNotFound: vi.fn(() => false),
  SEARCH_ACCESSIBLE_RECORDS_NOT_FOUND_STATUS: 404,
  SEARCH_NO_ACCESSIBLE_DOCUMENTS_FRAGMENT: '',
  useMutation: vi.fn(),
  withToast: vi.fn(),
}));

function makeMemoryStorage(): Storage {
  const data = new Map<string, string>();
  return {
    getItem: (key: string) => (data.has(key) ? (data.get(key) as string) : null),
    setItem: (key: string, value: string) => data.set(key, String(value)),
    removeItem: (key: string) => {
      data.delete(key);
    },
    clear: () => data.clear(),
    key: (index: number) => Array.from(data.keys())[index] ?? null,
    get length() {
      return data.size;
    },
  };
}

Object.defineProperty(globalThis, 'localStorage', { value: makeMemoryStorage(), writable: true, configurable: true });
Object.defineProperty(window, 'localStorage', { value: globalThis.localStorage, writable: true, configurable: true });

const { useChatStore, projectCapabilitiesKey } = await import('../store');
const { buildStreamChatRequestForSlot } = await import('../runtime');

const initialSettings = useChatStore.getState().settings;

function resetStore() {
  localStorage.clear();
  useChatStore.setState({
    slots: {},
    activeSlotId: null,
    scopedAgentCapabilities: {},
    projectScope: null,
    settings: { ...initialSettings, queryMode: 'agent' },
  });
}

beforeEach(() => resetStore());
afterEach(() => resetStore());

describe('a message carries the Actions choice', () => {
  it('sends nothing extra while it is on, so the server keeps every attached tool', () => {
    const slotId = useChatStore.getState().createSlot('conv-1');
    const caps = buildStreamChatRequestForSlot(slotId, 'hi')?.agentCapabilities;
    expect(caps).toBeDefined();
    expect(caps).not.toHaveProperty('actions');
    expect(caps).not.toHaveProperty('mcpServers');
  });

  it('from the assistant', () => {
    useChatStore.getState().setAgentCapabilities({ actions: false });
    const slotId = useChatStore.getState().createSlot('conv-1');
    expect(buildStreamChatRequestForSlot(slotId, 'hi')?.agentCapabilities).toMatchObject({ actions: false });
  });

  it('from an agent chat, with that agent\'s own choice and not the assistant\'s', () => {
    useChatStore.getState().setAgentCapabilities({ actions: false });
    const slotId = useChatStore.getState().createSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, { threadAgentId: 'agent-1' });
    expect(buildStreamChatRequestForSlot(slotId, 'hi')?.agentCapabilities).not.toHaveProperty('actions');
    useChatStore.getState().setScopedAgentCapabilities('agent-1', { actions: false });
    const request = buildStreamChatRequestForSlot(slotId, 'hi');
    expect(request?.agentId).toBe('agent-1');
    expect(request?.agentCapabilities).toMatchObject({ actions: false });
  });

  it('from a project chat, with the project\'s own choice', () => {
    useChatStore.getState().setScopedAgentCapabilities(projectCapabilitiesKey('p-1'), { actions: false });
    const slotId = useChatStore.getState().createSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, { projectId: 'p-1' });
    expect(buildStreamChatRequestForSlot(slotId, 'hi')?.agentCapabilities).toMatchObject({ actions: false });
  });

  it('never sends a separate MCP servers switch', () => {
    useChatStore.getState().setAgentCapabilities({ actions: false });
    const slotId = useChatStore.getState().createSlot('conv-1');
    expect(buildStreamChatRequestForSlot(slotId, 'hi')?.agentCapabilities).not.toHaveProperty('mcpServers');
  });
});
