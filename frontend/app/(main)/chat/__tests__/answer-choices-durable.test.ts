import { describe, expect, it, vi } from 'vitest';
import { withAnswerChoices } from '../answer-choices';
import { ChatApi } from '../api';
import { apiClient } from '@/lib/api';
import { toFollowups } from '../activity';

vi.mock('@/lib/api', () => ({ apiClient: { get: vi.fn() } }));

const BLOCK = { kind: 'answer_choices', id: 'blk1', label: 'Use another copy', options: [{ id: 'o1', recordId: 'r1' }, { id: 'o2' }] };

describe('a durable run\'s block of answer choices as the follow-ups route serves it', () => {
  it('leaves the suggested questions exactly as they were when the route has no block', () => {
    const read = withAnswerChoices(toFollowups([{ text: 'A?' }]), [{ text: 'A?' }]);
    expect(read).toEqual([{ text: 'A?' }]);
    expect(read.choices).toBeUndefined();
  });

  it('keeps the block beside the questions, which a reader of the questions alone never sees', () => {
    const items = [{ text: 'A?' }, BLOCK];
    const read = withAnswerChoices(toFollowups(items), items);
    expect(read).toEqual([{ text: 'A?' }]);
    expect(read.choices).toEqual({ id: 'blk1', label: 'Use another copy', options: [{ id: 'o1', recordId: 'r1' }, { id: 'o2' }] });
  });

  it('trusts no shape: a block that does not hold up is dropped, never partly shown', () => {
    for (const bad of [
      { ...BLOCK, options: [] },
      { ...BLOCK, id: '' },
      { ...BLOCK, label: '' },
      { ...BLOCK, options: [{ id: 'o1' }, { nope: true }] },
    ]) {
      expect(withAnswerChoices(toFollowups([]), [bad]).choices, JSON.stringify(bad)).toBeUndefined();
    }
    expect(withAnswerChoices(toFollowups([]), undefined).choices).toBeUndefined();
  });

  it('is read from the route and carried on the list the client already used', async () => {
    vi.mocked(apiClient.get).mockResolvedValueOnce({ data: { followups: [{ text: 'A?' }, BLOCK] } });
    const read = await ChatApi.getRunFollowups({ agentId: 'agent-1', sessionId: 'conv-1', runId: 'run-1' }, 0);
    expect(read).toEqual([{ text: 'A?' }]);
    expect(read.choices?.id).toBe('blk1');
  });
});
