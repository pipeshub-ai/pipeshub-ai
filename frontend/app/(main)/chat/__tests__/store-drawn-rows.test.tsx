import type { ThreadMessageLike } from '@assistant-ui/react';
import { act, cleanup, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { useChatStore, useStreamedSlot } from '../store';
import type { MessagePart } from '../types';

const SLOT = 'slot-1';
const text = (words: string) => [{ type: 'text' as const, text: words }];
const question = (id: string, words = `Question ${id}`): ThreadMessageLike => ({ id, role: 'user', content: text(words), metadata: { custom: { createdAt: '2026-12-24T10:00:00Z' } } });
const parts: MessagePart[] = [{ type: 'text', content: 'Answer', isFinal: true } as MessagePart];
/** Built anew each time, as the thread's rows are: its sources and author are new objects that say the same. */
const answer = (id: string, words = `Answer ${id}`, more: Record<string, unknown> = {}): ThreadMessageLike => ({
  id,
  role: 'assistant',
  content: text(words),
  metadata: { custom: { messageId: id, citationMaps: { citations: { c1: { content: 'words' } }, sources: {} }, author: { userId: 'u1' }, persistedParts: parts, ...more } },
});

beforeEach(() => {
  useChatStore.getState().reset();
  useChatStore.setState({ activeSlotId: SLOT, slots: {} });
  const slotId = useChatStore.getState().createSlot('conv-1');
  const slot = useChatStore.getState().slots[slotId];
  useChatStore.setState({ slots: { [SLOT]: { ...slot, messages: [question('q1'), answer('a1')], isStreaming: true } } });
});
afterEach(cleanup);

const slot = () => useChatStore.getState().slots[SLOT];
const update = (patch: Parameters<ReturnType<typeof useChatStore.getState>['updateSlot']>[1]) => act(() => useChatStore.getState().updateSlot(SLOT, patch));

describe('the words of an answer being written', () => {
  it('reach what draws them, and wake nothing else', () => {
    let asked = 0;
    const Row = () => {
      const streaming = useChatStore((s) => {
        asked += 1;
        return s.slots[SLOT]?.isStreaming;
      });
      return <p>{String(streaming)}</p>;
    };
    const Words = () => <b>{useStreamedSlot((s) => `${s.slots[SLOT]?.streamingContent}/${s.slots[SLOT]?.streamingParts.length}`)}</b>;
    const { container } = render(<><Row /><Words /></>);
    asked = 0;
    update({ streamingContent: 'Hello', streamingParts: parts });
    update({ streamingContent: 'Hello there', streamingCitationMaps: null });
    expect(container.querySelector('b')?.textContent).toBe('Hello there/1');
    expect(asked).toBe(0);
    expect(slot().streamingContent).toBe('Hello there');

    // Anything else in the slot is told to all, words and all.
    update({ streamingContent: '', isStreaming: false });
    expect(container.textContent).toBe('false/1');
  });

  it('do not swallow a change made while they are told', async () => {
    const Row = () => <p>{String(useChatStore((s) => s.slots[SLOT]?.isStreaming))}</p>;
    const Words = () => {
      const words = useStreamedSlot((s) => s.slots[SLOT]?.streamingContent);
      if (words === 'last' && useChatStore.getState().slots[SLOT].isStreaming) queueMicrotask(() => useChatStore.getState().updateSlot(SLOT, { isStreaming: false }));
      return <b>{words}</b>;
    };
    const { container } = render(<><Row /><Words /></>);
    await act(async () => useChatStore.getState().updateSlot(SLOT, { streamingContent: 'last' }));
    expect(container.textContent).toBe('falselast');
  });

  it('come with a status line cleared at every piece of them: clear already, that is told to nobody', () => {
    update({ currentStatusMessage: { id: 's1', status: 'searching', message: 'Searching…', timestamp: '' } });
    let told = 0;
    const stop = useChatStore.subscribe(() => (told += 1));
    update({ currentStatusMessage: null });
    expect(told).toBe(1);
    const { slots } = useChatStore.getState();
    for (let piece = 0; piece < 20; piece += 1) update({ currentStatusMessage: null });
    stop();
    expect(told).toBe(1);
    expect(useChatStore.getState().slots).toBe(slots);
  });

  it('are told one by one to who listens to the store itself', () => {
    const told: string[] = [];
    const stop = useChatStore.subscribe((s) => told.push(s.slots[SLOT].streamingContent));
    update({ streamingContent: 'one' });
    update({ streamingContent: 'one two' });
    stop();
    expect(told).toEqual(['one', 'one two']);
  });
});

describe('rows built anew', () => {
  it('that say the same stay the rows they were: an older page and a finished answer redraw only what is new', () => {
    const [q1, a1] = slot().messages;
    const next = [question('q0'), answer('a0'), question('q1'), answer('a1')];
    update({ messages: next });
    expect(slot().messages).toBe(next);
    expect(slot().messages.map((m) => m.id)).toEqual(['q0', 'a0', 'q1', 'a1']);
    expect(slot().messages[2]).toBe(q1);
    expect(slot().messages[3]).toBe(a1);
  });

  it.each([
    ['its words', answer('a1', 'Other words')],
    ['a field more', answer('a1', undefined, { status: 'stopped' })],
    ['its sources', answer('a1', undefined, { citationMaps: { citations: {}, sources: {} } })],
    ['its steps', answer('a1', undefined, { persistedParts: [...parts, ...parts] })],
  ])('that changed are new rows: %s', (_what, changed) => {
    update({ messages: [question('q1'), changed] });
    expect(slot().messages[1]).toBe(changed);
  });

  it('that lost a mark are new rows, though an empty one came with them', () => {
    update({ messages: [question('q1'), answer('a1', undefined, { status: 'stopped' })] });
    const changed = answer('a1', undefined, { confidence: undefined });
    update({ messages: [question('q1'), changed] });
    expect(slot().messages[1]).toBe(changed);
  });

  it('are taken as they are when none was there before', () => {
    const next = [question('q8'), answer('a8')];
    update({ messages: next });
    expect(slot().messages).toBe(next);
  });
});
