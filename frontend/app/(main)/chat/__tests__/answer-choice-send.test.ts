/**
 * A pick from a block of answer choices: what the request carries, and that one block is picked from once in a page.
 * The text sent is only what the conversation shows; the ids are what the server reads.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';

const slots: Record<string, { isStreaming: boolean; convId?: string | null }> = {};
vi.mock('../store', () => ({ useChatStore: { getState: () => ({ slots }) } }));
const buildRequest = vi.fn((_slot: string, message: string) => ({ query: message }));
vi.mock('../runtime', () => ({ buildStreamChatRequestForSlot: (slot: string, message: string) => buildRequest(slot, message) }));
const streamMessageForSlot = vi.fn();
vi.mock('../streaming', () => ({ streamMessageForSlot: (...args: unknown[]) => streamMessageForSlot(...args) }));

const { chooseAnswerChoice } = await import('../answer-choice-send');

const BLOCK = { id: 'blk-1', label: 'Pick another', options: [{ id: 'o1', recordId: 'rec-a' }, { id: 'o2' }] };
type Outcome = { sent: true } | { failed: { retry: boolean; code?: string | null } };
/** The stream as it tells the send whether the server took the turn, then resolves (it never rejects on a failure). */
const streamTells = (outcome: Outcome | null) => (...args: unknown[]) => {
  const options = args[3] as { onSendOutcome?: (o: Outcome) => void } | undefined;
  if (outcome) options?.onSendOutcome?.(outcome);
  return Promise.resolve();
};

describe('picking from a block of answer choices', () => {
  beforeEach(() => {
    streamMessageForSlot.mockReset();
    buildRequest.mockClear();
    slots['s1'] = { isStreaming: false, convId: 'conv-1' };
    streamMessageForSlot.mockImplementation(streamTells({ sent: true }));
  });

  it('sends the block and the option by id, beside the text it was given', async () => {
    expect(await chooseAnswerChoice('s1', { ...BLOCK, id: 'blk-ids' }, 'o2', 'Pick another: Option 2')).toBe(true);
    const [, text, request] = streamMessageForSlot.mock.calls[0]!;
    expect(text).toBe('Pick another: Option 2');
    expect(request.answers).toEqual([{ questionUuid: 'blk-ids', optionIds: ['o2'] }]);
  });

  it('sends nothing for an option the block does not hold', async () => {
    expect(await chooseAnswerChoice('s1', { ...BLOCK, id: 'blk-unknown' }, 'forged', 'x')).toBe(false);
    expect(streamMessageForSlot).not.toHaveBeenCalled();
  });

  it('sends nothing while the conversation is streaming', async () => {
    slots['s1'] = { isStreaming: true };
    expect(await chooseAnswerChoice('s1', { ...BLOCK, id: 'blk-busy' }, 'o1', 'x')).toBe(false);
    expect(streamMessageForSlot).not.toHaveBeenCalled();
  });

  it('sends a block once when it is picked twice', async () => {
    const block = { ...BLOCK, id: 'blk-twice' };
    expect(await chooseAnswerChoice('s1', block, 'o1', 'one')).toBe(true);
    expect(await chooseAnswerChoice('s1', block, 'o2', 'two')).toBe(false);
    expect(streamMessageForSlot).toHaveBeenCalledTimes(1);
  });

  it('allows the pick again after the send failed', async () => {
    const block = { ...BLOCK, id: 'blk-retry' };
    streamMessageForSlot.mockRejectedValueOnce(new Error('refused'));
    await expect(chooseAnswerChoice('s1', block, 'o1', 'one')).rejects.toThrow('refused');
    expect(await chooseAnswerChoice('s1', block, 'o1', 'one')).toBe(true);
  });

  it('allows the pick again when the server refused the send and the stream resolved', async () => {
    const block = { ...BLOCK, id: 'blk-refused' };
    streamMessageForSlot.mockImplementationOnce(streamTells({ failed: { retry: false, code: 'CONFLICT' } }));
    expect(await chooseAnswerChoice('s1', block, 'o1', 'one')).toBe(false);
    expect(await chooseAnswerChoice('s1', block, 'o1', 'one')).toBe(true);
    expect(streamMessageForSlot).toHaveBeenCalledTimes(2);
  });

  it('allows the pick again when the send was held back before it started', async () => {
    const block = { ...BLOCK, id: 'blk-held' };
    streamMessageForSlot.mockImplementationOnce(streamTells(null));
    expect(await chooseAnswerChoice('s1', block, 'o1', 'one')).toBe(false);
    expect(await chooseAnswerChoice('s1', block, 'o1', 'one')).toBe(true);
  });

  it('a pick in one conversation leaves a block of the same id in another one open', async () => {
    const block = { ...BLOCK, id: 'blk-shared' };
    slots['s2'] = { isStreaming: false, convId: 'conv-2' };
    expect(await chooseAnswerChoice('s1', block, 'o1', 'one')).toBe(true);
    expect(await chooseAnswerChoice('s2', block, 'o1', 'one')).toBe(true);
    expect(await chooseAnswerChoice('s2', block, 'o2', 'two')).toBe(false);
    expect(streamMessageForSlot).toHaveBeenCalledTimes(2);
  });
});
