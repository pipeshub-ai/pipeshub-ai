import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

const steering = vi.hoisted(() => ({ steerRunningTask: vi.fn() }));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => '/chat',
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock('@/chat/streaming', () => ({ cancelStreamForSlot: vi.fn(), streamRegenerateForSlot: vi.fn() }));
vi.mock('@/chat/steering', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/chat/steering')>()),
  steerRunningTask: (...args: unknown[]) => steering.steerRunningTask(...args),
}));
vi.mock('@/lib/hooks/use-chat-speech-recognition', () => ({
  useChatSpeechRecognition: () => ({
    isListening: false,
    isSupported: true,
    transcript: '',
    interimTranscript: '',
    unavailableReason: null,
    toggle: vi.fn(),
    stop: vi.fn(),
    resetTranscript: vi.fn(),
  }),
}));
vi.mock('@/chat/hooks/use-web-search-configured', () => ({
  useWebSearchConfigured: () => null,
  useWebSearchSwitchedOff: () => false,
  useWebSearchOrgOff: () => false,
}));

import { ChatInput } from '../chat-input';
import { useChatStore } from '@/chat/store';
import { chatSlots, useAuthStore } from '@/config';
import { clearSessionCache } from '@/lib/api/session-cache';
import { allowChatDraftWrites } from '@/lib/storage/chat-drafts';
import { useCommandStore } from '@/lib/store/command-store';
import { useToastStore } from '@/lib/store/toast-store';
import type { AttachmentRef, ChatSlot, UploadedFile } from '@/chat/types';

const initialChatState = useChatStore.getState();
type Props = React.ComponentProps<typeof ChatInput>;

const store = () => useChatStore.getState();

/** The store with nothing in it, then a chat for each id, the first one open. */
function openChats(...convIds: string[]): string[] {
  const ids = convIds.map((convId) => {
    const slotId = store().createSlot(convId);
    store().updateSlot(slotId, { isInitialized: true });
    return slotId;
  });
  act(() => store().setActiveSlot(ids[0]));
  return ids;
}
const goTo = (slotId: string | null) =>
  act(() => (slotId ? store().setActiveSlot(slotId) : store().clearActiveSlot()));
/** The first message of a new chat: its slot, as the send makes it, not named by the server yet. */
function startChat(patch: Partial<ChatSlot> = {}): string {
  let slotId = '';
  act(() => {
    slotId = store().createSlot(null);
    store().setActiveSlot(slotId);
    store().updateSlot(slotId, patch);
    store().updateSlot(slotId, { isStreaming: true, messages: [{ id: 'm1', role: 'user', content: [] }] as never });
  });
  return slotId;
}

const ref = (recordId: string): AttachmentRef => ({
  recordId,
  recordName: `${recordId}.pdf`,
  mimeType: 'application/pdf',
  extension: 'pdf',
  virtualRecordId: `v-${recordId}`,
});

/** Uploads that finish when the test says so, by file name. */
function uploads() {
  const out = new Map<string, { signal: AbortSignal; done(r: AttachmentRef): void; fail(e: Error): void }>();
  const onUploadFile = vi.fn(
    (file: File, signal: AbortSignal) =>
      new Promise<AttachmentRef>((resolve, reject) => {
        out.set(file.name, { signal, done: resolve, fail: reject });
      }),
  );
  const finish = (name: string, recordId: string) => act(async () => out.get(name)!.done(ref(recordId)));
  const fail = (name: string) => act(async () => out.get(name)!.fail(new Error('The file server is busy.')));
  return { onUploadFile, finish, fail, signalOf: (name: string) => out.get(name)!.signal };
}

function renderBox(props: Partial<Props> = {}) {
  const onSend = vi.fn();
  const box = (more: Partial<Props> = {}) => (
    <Theme>
      <ChatInput onSend={onSend} persistDraft onUploadFile={async (file) => ref(file.name)} {...props} {...more} />
    </Theme>
  );
  const utils = render(box());
  return { onSend, ...utils, update: (more: Partial<Props>) => utils.rerender(box(more)) };
}

const composer = () => screen.getByPlaceholderText('Ask anything...') as HTMLTextAreaElement;
const type = (text: string) => fireEvent.change(composer(), { target: { value: text } });
const enter = () => act(async () => void fireEvent.keyDown(composer(), { key: 'Enter' }));
const chip = (name: string) => screen.queryByText(name);
const retry = (name: string) => screen.queryByRole('button', { name: `Retry uploading ${name}` });
const pdf = (name: string) => new File(['%PDF'], name, { type: 'application/pdf' });
const pick = (...files: File[]) =>
  act(async () => void fireEvent.change(document.querySelector('input[type="file"]')!, { target: { files } }));

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  allowChatDraftWrites();
  useAuthStore.setState({ user: { id: 'u1' } } as never);
  useChatStore.setState(initialChatState, true);
  useChatStore.setState({ settings: { ...initialChatState.settings, queryMode: 'chat' } });
  useToastStore.setState({ toasts: [] });
  steering.steerRunningTask.mockReset();
});

afterEach(() => {
  cleanup();
  clearSessionCache();
  useAuthStore.setState({ user: null, accessToken: null } as never);
  vi.restoreAllMocks();
});

describe('ChatInput: a picked file belongs to the chat it was picked in', () => {
  it('waits there while another chat is open, which neither shows nor sends it, and is back with the text', async () => {
    const [delta, lunch] = openChats('conv-delta', 'conv-lunch');
    const { onSend } = renderBox();
    await pick(pdf('offer.pdf'));
    type('please check this');

    goTo(lunch);
    expect(chip('offer.pdf')).toBeNull();
    type('what is for lunch?');
    await enter();
    expect(onSend).toHaveBeenCalledExactlyOnceWith('what is for lunch?', undefined, undefined);

    goTo(delta);
    expect(composer().value).toBe('please check this');
    expect(chip('offer.pdf')).toBeTruthy();
    await enter();
    expect(onSend).toHaveBeenLastCalledWith('please check this', [ref('offer.pdf')], undefined);
    expect(chip('offer.pdf')).toBeNull();
  });

  it('is still there when the page drew the box anew meanwhile', async () => {
    openChats('conv-1');
    const first = renderBox();
    await pick(pdf('plan.pdf'));
    first.unmount();

    const { onSend } = renderBox();
    expect(chip('plan.pdf')).toBeTruthy();
    await enter();
    expect(onSend).toHaveBeenCalledWith('', [ref('plan.pdf')], undefined);
  });

  it('is still there when so many chats were opened since that this one had to be loaded again', async () => {
    const [first, second] = openChats('conv-1', 'conv-2');
    renderBox();
    await pick(pdf('plan.pdf'));
    goTo(second);
    act(() => store().evictSlot(first));

    act(() => void openChats('conv-1'));
    expect(chip('plan.pdf')).toBeTruthy();
  });

  it('goes on uploading while another chat is open, and is ready on return', async () => {
    const [first, second] = openChats('conv-1', 'conv-2');
    const up = uploads();
    const { onSend } = renderBox({ onUploadFile: up.onUploadFile });
    await pick(pdf('big.pdf'));

    goTo(second);
    expect(screen.queryByLabelText('Uploading big.pdf')).toBeNull();
    // Nothing uploads in this chat, so its message does not wait.
    type('hello');
    await enter();
    expect(onSend).toHaveBeenCalledExactlyOnceWith('hello', undefined, undefined);
    await up.finish('big.pdf', 'rec-big');
    expect(chip('big.pdf')).toBeNull();

    goTo(first);
    expect(chip('big.pdf')).toBeTruthy();
    expect(screen.queryByLabelText('Uploading big.pdf')).toBeNull();
    await enter();
    expect(onSend).toHaveBeenLastCalledWith('', [ref('rec-big')], undefined);
  });

  it('goes on uploading when the box is drawn anew, and the new box shows the end of it', async () => {
    openChats('conv-1');
    const up = uploads();
    const first = renderBox({ onUploadFile: up.onUploadFile });
    await pick(pdf('big.pdf'));
    first.unmount();
    expect(up.signalOf('big.pdf').aborted).toBe(false);

    const { onSend } = renderBox({ onUploadFile: up.onUploadFile });
    expect(screen.queryByLabelText('Uploading big.pdf')).toBeTruthy();
    await up.finish('big.pdf', 'rec-big');
    expect(up.onUploadFile).toHaveBeenCalledTimes(1);
    await enter();
    expect(onSend).toHaveBeenCalledWith('', [ref('rec-big')], undefined);
  });

  it('says on return that its upload failed meanwhile, with its retry', async () => {
    const [first, second] = openChats('conv-1', 'conv-2');
    const up = uploads();
    renderBox({ onUploadFile: up.onUploadFile });
    await pick(pdf('big.pdf'));
    goTo(second);
    await up.fail('big.pdf');
    expect(retry('big.pdf')).toBeNull();

    goTo(first);
    fireEvent.click(retry('big.pdf')!);
    await up.finish('big.pdf', 'rec-big');
    expect(up.onUploadFile).toHaveBeenCalledTimes(2);
    expect(retry('big.pdf')).toBeNull();
    expect(chip('big.pdf')).toBeTruthy();
  });

  it('its open preview is closed when another chat is opened, and stays closed on return', async () => {
    const [first, second] = openChats('conv-1', 'conv-2');
    renderBox();
    const text = Array.from({ length: 200 }, (_, i) => `Line ${i} of the pasted log`).join('\n');
    // jsdom's File cannot be read as text.
    const pasted = Object.assign(File.prototype, { text: async () => text });
    await act(async () => void fireEvent.paste(composer(), { clipboardData: { items: [], getData: () => text } }));
    fireEvent.click(screen.getByRole('button', { name: /^Pasted text, / }));
    expect(screen.queryByRole('dialog')).toBeTruthy();

    goTo(second);
    expect(screen.queryByRole('dialog')).toBeNull();
    goTo(first);
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(chip('Pasted text')).toBeTruthy();
    delete (pasted as { text?: unknown }).text;
  });

  it('can be removed after coming back, on the server too', async () => {
    const [first, second] = openChats('conv-1', 'conv-2');
    const onDeleteFile = vi.fn();
    renderBox({ onDeleteFile });
    await pick(pdf('plan.pdf'));
    goTo(second);
    goTo(first);

    fireEvent.click(screen.getByRole('button', { name: 'Remove plan.pdf' }));
    expect(onDeleteFile).toHaveBeenCalledExactlyOnceWith('plan.pdf');
    goTo(second);
    goTo(first);
    expect(chip('plan.pdf')).toBeNull();
  });
});

describe('ChatInput: the files of a new chat', () => {
  it('stay in it when it gets its id, and the next new chat starts without them', async () => {
    renderBox();
    const slotId = startChat();
    await pick(pdf('next.pdf'));

    act(() => store().resolveSlotConvId(slotId, 'conv-9'));
    expect(chip('next.pdf')).toBeTruthy();

    goTo(null);
    expect(chip('next.pdf')).toBeNull();
    goTo(slotId);
    expect(chip('next.pdf')).toBeTruthy();
  });

  it('stay in it when it gets its id while another chat is open', async () => {
    renderBox();
    const slotId = startChat();
    await pick(pdf('next.pdf'));

    goTo(null);
    expect(chip('next.pdf')).toBeNull();
    act(() => store().resolveSlotConvId(slotId, 'conv-9'));
    expect(chip('next.pdf')).toBeNull();

    goTo(slotId);
    expect(chip('next.pdf')).toBeTruthy();
  });

  it('go with its first message: the box the page draws for the chat holds none of them', async () => {
    let slotId = '';
    const onSend = vi.fn(async () => {
      slotId = startChat();
    });
    const centred = renderBox({ onSend });
    await pick(pdf('plan.pdf'));
    type('My first question');
    await enter();
    expect(onSend).toHaveBeenCalledWith('My first question', [ref('plan.pdf')], undefined);
    centred.unmount();

    renderBox();
    expect(chip('plan.pdf')).toBeNull();
    act(() => store().resolveSlotConvId(slotId, 'conv-9'));
    expect(chip('plan.pdf')).toBeNull();
    goTo(null);
    expect(chip('plan.pdf')).toBeNull();
  });

  it('one left out of the first message stays in that chat with its retry, not in the next new chat', async () => {
    const up = uploads();
    const centred = renderBox({ onUploadFile: up.onUploadFile, onSend: vi.fn(async () => void startChat()) });
    await pick(pdf('good.pdf'), pdf('bad.pdf'));
    await up.finish('good.pdf', 'rec-good');
    await up.fail('bad.pdf');
    type('Compare these');
    await enter();
    centred.unmount();

    renderBox({ onUploadFile: up.onUploadFile });
    expect(chip('good.pdf')).toBeNull();
    expect(retry('bad.pdf')).toBeTruthy();
    goTo(null);
    expect(retry('bad.pdf')).toBeNull();
  });

  it('stay in the open chat when another model is asked beside it', async () => {
    const up = uploads();
    renderBox({ onUploadFile: up.onUploadFile });
    await pick(pdf('bad.pdf'));
    await up.fail('bad.pdf');
    act(() => {
      const beside = store().createSlot(null);
      store().updateSlot(beside, { isStreaming: true });
    });
    expect(retry('bad.pdf')).toBeTruthy();
    startChat();
    expect(retry('bad.pdf')).toBeTruthy();
  });

  it('go along into a project\u2019s new chat and back, as the text does; an agent\u2019s new chat has its own', async () => {
    const box = renderBox();
    await pick(pdf('mine.pdf'));
    type('Summarise this file');

    act(() => store().setActiveProjectId('p1'));
    expect(composer().value).toBe('Summarise this file');
    expect(chip('mine.pdf')).toBeTruthy();
    act(() => store().setActiveProjectId(null));
    expect(chip('mine.pdf')).toBeTruthy();

    box.update({ isAgentChat: true, agentId: 'agent-7' });
    expect(composer().value).toBe('');
    expect(chip('mine.pdf')).toBeNull();
    await pick(pdf('agent.pdf'));
    box.update({ isAgentChat: true, agentId: 'agent-8' });
    expect(chip('agent.pdf')).toBeNull();
    box.update({ isAgentChat: true, agentId: 'agent-7' });
    expect(chip('agent.pdf')).toBeTruthy();
    box.update({});
    expect(composer().value).toBe('Summarise this file');
    expect(chip('mine.pdf')).toBeTruthy();
  });

  it('are in the box again when its first message is taken back (no AI model yet), whichever chat is open then', async () => {
    const [other] = openChats('conv-1');
    goTo(null);
    const up = uploads();
    renderBox({ onUploadFile: up.onUploadFile });
    for (const openThen of [null, other]) {
      const slotId = startChat();
      await pick(pdf('next.pdf'));
      await up.fail('next.pdf');
      if (openThen) goTo(openThen);
      act(() => store().updateSlot(slotId, { isStreaming: false, messages: [] }));
      goTo(null);
      expect(retry('next.pdf')).toBeTruthy();
      fireEvent.click(screen.getByRole('button', { name: 'Remove next.pdf' }));
      expect(chip('next.pdf')).toBeNull();
    }
  });

  it('stay in the box when the new chat is made a temporary one, and back', async () => {
    renderBox();
    await pick(pdf('mine.pdf'));
    let slotId = '';
    act(() => {
      slotId = store().createSlot(null);
      store().setActiveSlot(slotId);
      store().setTemporaryChat(slotId, true);
    });
    expect(chip('mine.pdf')).toBeTruthy();
    act(() => store().setTemporaryChat(slotId, false));
    expect(chip('mine.pdf')).toBeTruthy();
  });
});

describe('ChatInput: picked files while a question is edited', () => {
  const startEdit = () =>
    act(() => useCommandStore.getState().dispatch('showEditQuery', { messageId: 'm-3', text: 'Original', attachments: [ref('stored')] }));

  it('wait in their chat when another one is opened during the edit', async () => {
    const [first, second] = openChats('conv-1', 'conv-2');
    renderBox();
    await pick(pdf('mine.pdf'));
    startEdit();
    expect(chip('stored.pdf')).toBeTruthy();
    expect(chip('mine.pdf')).toBeNull();

    goTo(second);
    expect(chip('mine.pdf')).toBeNull();
    expect(chip('stored.pdf')).toBeNull();

    goTo(first);
    expect(chip('mine.pdf')).toBeTruthy();
    expect(chip('stored.pdf')).toBeNull();
  });

  it('are back after the edit when the page drew the box anew, and the edited question\u2019s own are not', async () => {
    openChats('conv-1');
    const first = renderBox();
    await pick(pdf('mine.pdf'));
    startEdit();
    first.unmount();

    renderBox();
    expect(chip('mine.pdf')).toBeTruthy();
    expect(chip('stored.pdf')).toBeNull();
  });

  it('go on uploading behind the edit', async () => {
    openChats('conv-1');
    const up = uploads();
    renderBox({ onUploadFile: up.onUploadFile });
    await pick(pdf('mine.pdf'));
    startEdit();
    await up.finish('mine.pdf', 'rec-mine');
    fireEvent.keyDown(composer(), { key: 'Escape' });
    expect(chip('mine.pdf')).toBeTruthy();
    expect(screen.queryByLabelText('Uploading mine.pdf')).toBeNull();
  });
});

describe('ChatInput: files of a message that did not go', () => {
  it('leave the box with the message, and a refusal puts them back', async () => {
    const [first, second] = openChats('conv-1', 'conv-2');
    let refuse!: () => void;
    const onSend = vi.fn(() => new Promise<boolean>((resolve) => (refuse = () => resolve(false))));
    renderBox({ onSend });
    await pick(pdf('plan.pdf'));
    type('A question');
    await enter();
    expect(chip('plan.pdf')).toBeNull();
    // A second press sends nothing more.
    await enter();
    expect(onSend).toHaveBeenCalledTimes(1);

    await act(async () => refuse());
    expect(chip('plan.pdf')).toBeTruthy();
    // With another chat open by then, they wait with the message above the box of the chat it was sent from.
    await enter();
    goTo(second);
    await act(async () => refuse());
    expect(chip('plan.pdf')).toBeNull();
    goTo(first);
    expect(chip('plan.pdf')).toBeNull();
    expect(store().slots[first]?.queue).toMatchObject([{ query: 'A question', attachments: [ref('plan.pdf')] }]);
  });

  describe('for a running task', () => {
    const durableRun = { agentId: 'agent-1', sessionId: 'conv-1', runId: 'run-1' };

    it('one that failed to upload stays with its retry: only what was sent leaves', async () => {
      const [first] = openChats('conv-1');
      act(() => store().updateSlot(first, { isStreaming: true, durableRun }));
      steering.steerRunningTask.mockResolvedValueOnce({ status: 'queued', messageSeq: 1 });
      const up = uploads();
      renderBox({ onUploadFile: up.onUploadFile });
      await pick(pdf('good.pdf'), pdf('bad.pdf'));
      await up.finish('good.pdf', 'rec-good');
      await up.fail('bad.pdf');
      type('With this file');
      await enter();

      expect(steering.steerRunningTask).toHaveBeenCalledWith(first, 'With this file', [ref('rec-good')]);
      expect(chip('good.pdf')).toBeNull();
      expect(retry('bad.pdf')).toBeTruthy();
    });

    describe('with another chat opened before the answer', () => {
      const sendThenLeave = async () => {
        const [first, second] = openChats('conv-1', 'conv-2');
        act(() => store().updateSlot(first, { isStreaming: true, durableRun }));
        let answer!: (outcome: { status: string }) => void;
        steering.steerRunningTask.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
        const { onSend } = renderBox();
        await pick(pdf('plan.pdf'));
        type('With this file');
        await enter();
        type('and then');
        goTo(second);
        act(() => store().updateSlot(first, { isStreaming: false, durableRun: null }));
        return { first, onSend, answer: (status: string) => act(async () => answer({ status })) };
      };
      const sent = { query: 'With this file', attachments: [ref('plan.pdf')] };

      it('that ended: nothing is sent there, and the message waits its turn in its own chat, with its files', async () => {
        const { first, onSend, answer } = await sendThenLeave();
        await answer('not_active');
        expect(onSend).not.toHaveBeenCalled();
        expect(composer().value).toBe('');
        expect(chip('plan.pdf')).toBeNull();
        expect(store().slots[first]?.queue).toMatchObject([sent]);
        expect(store().slots[first]?.queue?.[0]).not.toHaveProperty('failed');

        goTo(first);
        expect(composer().value).toBe('and then');
        expect(chip('plan.pdf')).toBeNull();
      });

      it('that refused it: the message waits in its own chat for Retry, with the reason', async () => {
        const { first, onSend, answer } = await sendThenLeave();
        await answer('refused');
        expect(onSend).not.toHaveBeenCalled();
        expect(store().slots[first]?.queue).toMatchObject([{ ...sent, failed: expect.stringContaining("Couldn't add this") }]);
      });
    });
  });
});

describe('ChatInput: files, signing out and an extension that moves them', () => {
  it('are gone once the session ends, uploads stopped', async () => {
    openChats('conv-1');
    const up = uploads();
    const first = renderBox({ onUploadFile: up.onUploadFile });
    await pick(pdf('done.pdf'), pdf('big.pdf'));
    await up.finish('done.pdf', 'rec-done');

    act(() => clearSessionCache());
    expect(up.signalOf('big.pdf').aborted).toBe(true);
    first.unmount();
    act(() => void openChats('conv-1'));
    renderBox();
    expect(chip('done.pdf')).toBeNull();
    expect(chip('big.pdf')).toBeNull();
  });

  it('of a message refused only after the sign-out never come back: the next person has the box by then', async () => {
    let refuse!: () => void;
    const onSend = vi.fn(() => new Promise<boolean>((resolve) => (refuse = () => resolve(false))));
    const first = renderBox({ onSend });
    await pick(pdf('salary.pdf'));
    type('Is this right?');
    await enter();
    expect(onSend).toHaveBeenCalledTimes(1);

    act(() => clearSessionCache());
    first.unmount();
    act(() => useAuthStore.setState({ user: { id: 'u2' } } as never));
    renderBox();
    await act(async () => refuse());
    expect(chip('salary.pdf')).toBeNull();
    expect(composer().value).toBe('');
  });

  it('taken out of one box and given to another by the extension, an upload that ended in between is not lost', async () => {
    const plain = chatSlots.useComposerInput;
    let files: { list: UploadedFile[]; set(next: UploadedFile[]): void } | undefined;
    vi.spyOn(chatSlots, 'useComposerInput').mockImplementation((opts) => {
      files = opts.files;
      return plain(opts);
    });
    const [first, second] = openChats('conv-1', 'conv-2');
    const up = uploads();
    const { onSend } = renderBox({ onUploadFile: up.onUploadFile });
    await pick(pdf('done.pdf'), pdf('big.pdf'));
    await up.finish('done.pdf', 'rec-done');

    const held = files!.list;
    act(() => files!.set([]));
    expect(chip('done.pdf')).toBeNull();
    await up.finish('big.pdf', 'rec-big');
    goTo(second);
    act(() => files!.set(held));
    expect(screen.queryByLabelText('Uploading big.pdf')).toBeNull();
    await enter();
    expect(onSend).toHaveBeenCalledWith('', [ref('rec-done'), ref('rec-big')], undefined);
    goTo(first);
    expect(chip('done.pdf')).toBeNull();
  });
});
