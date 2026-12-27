/**
 * A chat started with the + on a project's "Your chats" is its author's alone, whatever the project's setting for new
 * chats: its first request asks for that. Any other new chat in the project asks for nothing, so the setting decides.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';

// See reasoning-effort.test.ts: auth-store hydrates from localStorage at import.
vi.mock('@/lib/store/auth-store', () => ({
  useAuthStore: { getState: () => ({ isHydrated: true }) },
  hydrateAuthStore: vi.fn(),
  LOGIN_NAVIGATION_EVENT: 'pipeshub:request-login-navigation',
}));
const streamMessageForSlot = vi.hoisted(() => vi.fn());
vi.mock('../streaming', () => ({ streamMessageForSlot, cancelStreamForSlot: vi.fn() }));
vi.mock('../utils/fetch-models-for-context', () => ({ fetchModelsForContext: vi.fn() }));

const { useChatStore, ASSISTANT_CTX } = await import('../store');
const { buildExternalStoreConfig } = await import('../runtime');
const { sendChatMessage } = await import('../send-chat-message');

/** Types a question on the page, as the composer sends it, and returns the request that went out. */
async function send(): Promise<Record<string, unknown>> {
  let sent: unknown;
  const aui = {
    thread: () => ({
      append: (message: unknown) => {
        sent = buildExternalStoreConfig(useChatStore.getState().activeSlotId!).onNew!(message as never);
      },
    }),
  };
  expect(sendChatMessage(aui as never, 'hello')).toBe(true);
  await sent;
  return streamMessageForSlot.mock.calls.at(-1)![2];
}

/** What the + does: a new chat in `projectId`, marked as its author's alone. */
function startOnlyMe(projectId: string) {
  useChatStore.getState().clearActiveSlot();
  window.history.replaceState(null, '', `/chat/?projectId=${projectId}`);
  useChatStore.setState({ onlyMeChatIn: projectId });
}

beforeEach(() => {
  streamMessageForSlot.mockReset();
  useChatStore.getState().reset();
  useChatStore.getState().setDefaultModelForCtx(ASSISTANT_CTX, { modelKey: 'm', modelName: 'm', modelFriendlyName: 'M' });
  window.history.replaceState(null, '', '/chat/?projectId=p1');
});

describe('a new chat only its author can see', () => {
  it('asks for it with the first message, once', async () => {
    startOnlyMe('p1');
    expect(await send()).toMatchObject({ projectId: 'p1', projectVisibility: 'private' });

    // The next new chat follows the project's setting again.
    useChatStore.getState().clearActiveSlot();
    const next = await send();
    expect(next.projectId).toBe('p1');
    expect(next).not.toHaveProperty('projectVisibility');
  });

  it('holds while the page opens on the project, which it learns a moment later', async () => {
    startOnlyMe('p1');
    useChatStore.getState().setActiveProjectId(null);
    useChatStore.getState().setActiveProjectId('p1');
    expect(await send()).toMatchObject({ projectVisibility: 'private' });
  });

  it('goes with neither another project nor a chat opened meanwhile', async () => {
    startOnlyMe('p1');
    useChatStore.getState().setActiveProjectId('p2');
    window.history.replaceState(null, '', '/chat/?projectId=p2');
    expect(await send()).not.toHaveProperty('projectVisibility');

    startOnlyMe('p1');
    useChatStore.getState().setActiveSlot(useChatStore.getState().createSlot('c1'));
    expect(useChatStore.getState().onlyMeChatIn).toBeNull();
  });
});
