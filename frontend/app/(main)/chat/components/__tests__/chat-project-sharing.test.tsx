/** The Share panel's setting for whether the people of a chat's project can read it. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import type { ProjectSummary } from '@/chat/project-types';

const mocks = vi.hoisted(() => ({ fetchConversation: vi.fn(), setVisibility: vi.fn(), failed: vi.fn(), success: vi.fn() }));
vi.mock('@/chat/api', () => ({ ChatApi: { fetchConversation: mocks.fetchConversation } }));
vi.mock('@/chat/project-api', () => ({ ProjectApi: { setConversationProjectVisibility: mocks.setVisibility } }));
vi.mock('@/lib/api/error-toast', () => ({ toastApiFailure: mocks.failed }));
vi.mock('@/lib/store/toast-store', () => ({ toast: { success: mocks.success } }));

import { useChatStore } from '@/chat/store';
import { ChatProjectSharing } from '../chat-project-sharing';

const chatIs = (projectVisibility?: 'private' | 'project', projectId: string | null = 'p1') =>
  mocks.fetchConversation.mockResolvedValue({ conversation: { projectId, projectVisibility } });
const choice = () => screen.findByRole('combobox', { name: 'People in Launch' });

async function pick(name: string) {
  fireEvent.keyDown(await choice(), { key: 'Enter' });
  const option = await screen.findByRole('option', { name });
  act(() => option.focus());
  fireEvent.keyDown(option, { key: 'Enter' });
}

let slotId = '';
beforeEach(() => {
  installBrowserShims();
  Element.prototype.scrollIntoView = vi.fn();
  vi.clearAllMocks();
  useChatStore.setState({ slots: {}, projects: [{ _id: 'p1', name: 'Launch' } as ProjectSummary] });
  slotId = useChatStore.getState().createSlot('c1');
  useChatStore.getState().updateSlot(slotId, { projectVisibility: 'private' });
});

afterEach(cleanup);

describe('ChatProjectSharing', () => {
  it('lets the project read the chat, and tells the open copy', async () => {
    chatIs('private');
    mocks.setVisibility.mockResolvedValue(undefined);
    renderInTheme(<ChatProjectSharing conversationId="c1" />);
    expect((await choice()).textContent).toBe('No access');

    await pick('Can view');

    expect(mocks.setVisibility).toHaveBeenCalledWith('c1', 'project', { quiet: true });
    await waitFor(() => expect(mocks.success).toHaveBeenCalled());
    expect((await choice()).textContent).toBe('Can view');
    expect(screen.getByText('Everyone who can open the project can read this chat.')).toBeTruthy();
    expect(useChatStore.getState().slots[slotId].projectVisibility).toBe('project');
  });

  it('makes a chat the project can read private again', async () => {
    chatIs('project');
    mocks.setVisibility.mockResolvedValue(undefined);
    renderInTheme(<ChatProjectSharing conversationId="c1" />);

    await pick('No access');

    expect(mocks.setVisibility).toHaveBeenCalledWith('c1', 'private', { quiet: true });
    await waitFor(async () => expect((await choice()).textContent).toBe('No access'));
  });

  it('goes back to what it was when the save fails, and says why', async () => {
    chatIs('project');
    const refusal = new Error('refused');
    mocks.setVisibility.mockRejectedValue(refusal);
    renderInTheme(<ChatProjectSharing conversationId="c1" />);

    await pick('No access');

    await waitFor(() => expect(mocks.failed).toHaveBeenCalledWith(refusal, "Couldn't change who can read this chat"));
    expect((await choice()).textContent).toBe('Can view');
    expect(screen.getByText('Everyone who can open the project can read this chat.')).toBeTruthy();
    expect(useChatStore.getState().slots[slotId].projectVisibility).toBe('private');
    expect(mocks.success).not.toHaveBeenCalled();
  });

  it('offers no choice when what holds now could not be read', async () => {
    mocks.fetchConversation.mockRejectedValue(new Error('down'));
    renderInTheme(<ChatProjectSharing conversationId="c1" />);
    expect(await screen.findByText(/^Couldn't check whether people in the project can read this chat/)).toBeTruthy();
    expect(screen.queryByRole('combobox')).toBeNull();
  });

  it('shows nothing for a chat that has left its project', async () => {
    chatIs(undefined, null);
    renderInTheme(<ChatProjectSharing conversationId="c1" />);
    await act(async () => {});
    expect(screen.queryByText(/People in/)).toBeNull();
  });
});
