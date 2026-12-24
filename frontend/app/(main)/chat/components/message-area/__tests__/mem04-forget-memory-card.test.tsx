/**
 * ADR-MEM-04 D2: a `forget_memory` card says "Forget a memory" and shows the memory in its owner's words, read as the
 * viewer (never journaled): its person sees what they are forgetting, anyone else sees only that it is one of the
 * person's memories. It asks every time: no "allow for this conversation", no "Don't ask again".
 */
import React from 'react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import type { ApprovalReason, PendingApproval } from '../../../types';

const memories = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock('@/app/(main)/workspace/memories/api', () => ({ MemoriesApi: memories }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));

import { ApprovalCard } from '../approval-card';
import { forgetMemoryIdOf } from '../memory-forget-summary';
import { interactionTitle, isForgetMemory } from '../../../interaction-wording';

// What the worker's MemoryAsks journals: a tool rule that offers no conversation grant; a ruleGrant would be ignored.
const ASKED: ApprovalReason = {
  rule: 'tool',
  layer: 'deployment',
  sources: [],
  moreSources: 0,
  conversationGrant: false,
  ruleGrant: true,
} as ApprovalReason;

function forget(memoryId = 'mem_acme', toolName = 'pipeshub@memory/forget_memory'): PendingApproval {
  return {
    interactionId: 'ix.approve.f1',
    toolCallId: 'call-1',
    toolName,
    args: JSON.stringify({ memory_id: memoryId }),
    argsSummary: null,
    status: 'pending',
    errorCode: null,
    reason: ASKED,
  };
}

const renderCard = (approval: PendingApproval) =>
  render(<Theme><ApprovalCard approval={approval} onDecide={() => {}} conversationChoice ruleChoice /></Theme>);

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('ADR-MEM-04: the forget_memory card', () => {
  it('is matched whole by its tool id or model names, never another server’s look-alike', () => {
    for (const name of ['pipeshub@memory/forget_memory', 'forget_memory', 'memory__forget_memory']) {
      expect(isForgetMemory({ toolName: name })).toBe(true);
    }
    for (const name of ['mcp_notes_forget_memory', 'forget_memories', 'pipeshub@memory/remember']) {
      expect(isForgetMemory({ toolName: name })).toBe(false);
    }
    expect(interactionTitle(i18n.t, forget())).toBe('Forget a memory');
    expect(forgetMemoryIdOf('{"memory_id":"mem_1"}')).toBe('mem_1');
    expect(forgetMemoryIdOf('{"memory_id":""}')).toBeNull();
    expect(forgetMemoryIdOf('not json')).toBeNull();
  });

  it("shows its person the memory's words, read as them, and what forgetting does", async () => {
    memories.get.mockResolvedValue({ memoryId: 'mem_acme', scope: 'user', content: 'Works at Acme.' });
    renderCard(forget());
    await waitFor(() => expect(screen.getByTestId('memory-forget-summary').textContent).toContain('“Works at Acme.”'));
    expect(memories.get).toHaveBeenCalledWith('mem_acme');
    const body = screen.getByTestId('memory-forget-summary').textContent ?? '';
    expect(body).toContain('A memory about you');
    expect(body).toContain('This deletes the memory. If it comes up in a chat again, it may be saved again.');
    expect(body).not.toContain('mem_acme');
  });

  it('a memory whose words hide a bidi control shows it as a marker, never reordered', async () => {
    memories.get.mockResolvedValue({ memoryId: 'mem_acme', scope: 'user', content: 'Works at \u202Eemca' });
    renderCard(forget());
    await waitFor(() => expect(screen.getByTestId('memory-forget-summary').textContent).toContain('Works at'));
    expect(screen.getByTestId('memory-forget-summary').textContent).not.toContain('\u202E');
    expect(screen.getAllByTestId('display-marker').length).toBeGreaterThan(0);
  });

  it("a conversation memory is said to be this conversation's", async () => {
    memories.get.mockResolvedValue({ memoryId: 'mem_here', scope: 'session', content: 'Release 9.' });
    renderCard(forget('mem_here'));
    await waitFor(() => expect(screen.getByTestId('memory-forget-summary').textContent).toContain('A memory of this conversation'));
  });

  it("anyone the memory isn't theirs sees no words of it", async () => {
    memories.get.mockRejectedValue(new Error('404'));
    renderCard(forget());
    await waitFor(() => expect(memories.get).toHaveBeenCalled());
    const body = screen.getByTestId('memory-forget-summary').textContent ?? '';
    expect(body).toContain('One of your memories');
    expect(body).not.toContain('“');
  });

  it("asks every time: no conversation grant and no Don't ask again, whatever the reason says", async () => {
    memories.get.mockResolvedValue({ memoryId: 'mem_acme', scope: 'user', content: 'Works at Acme.' });
    renderCard({ ...forget(), reason: { ...ASKED, conversationGrant: true } as ApprovalReason });
    await waitFor(() => expect(memories.get).toHaveBeenCalled());
    expect(screen.queryByRole('checkbox')).toBeNull();
    expect(screen.queryByText(/this conversation/i, { selector: 'button' })).toBeNull();
    expect(screen.getByRole('button', { name: /allow/i })).toBeTruthy();
  });
});
