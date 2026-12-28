import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, cleanup, fireEvent, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

const h = vi.hoisted(() => ({
  slot: { convId: 'conv-1', threadAgentId: undefined as string | undefined, isOwner: true as boolean | null },
}));

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en-US' } }),
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({
  MaterialIcon: ({ name }: { name: string }) => <span data-icon={name} />,
}));
vi.mock('@/lib/hooks/use-chat-speech-synthesis', () => ({
  useChatSpeechSynthesis: () => ({ isSupported: false, isSpeaking: false, speak: vi.fn(), stop: vi.fn() }),
}));
// The last answer also registers the /copy and /feedback commands (our side).
vi.mock('@/lib/store/command-store', () => ({
  useCommandStore: { getState: () => ({ dispatch: vi.fn(), register: vi.fn(), unregister: vi.fn() }) },
}));
vi.mock('@/lib/store/toast-store', () => ({ toast: { success: vi.fn(), error: vi.fn() } }));
vi.mock('@/app/(main)/agents/api', () => ({ AgentsApi: {} }));
vi.mock('../../../api', () => ({ ChatApi: {} }));
vi.mock('../../../store', () => {
  const state = () => ({
    activeSlotId: 's1',
    slots: { s1: h.slot },
    // Our MessageActions reads the model catalog for the answer's model badge.
    settings: { availableModels: [] },
    bumpConversationsVersion: vi.fn(),
  });
  const useChatStore = Object.assign((selector: (s: ReturnType<typeof state>) => unknown) => selector(state()), {
    getState: state,
  });
  return { useChatStore };
});

import { MessageActions } from '../message-actions';
import { buildCitationMapsFromStreaming } from '../response-tabs/citations/utils';
import { toast } from '@/lib/store/toast-store';

const renderActions = (props: Partial<React.ComponentProps<typeof MessageActions>> = {}) =>
  render(
    <Theme>
      <MessageActions content="The roadmap has 3 themes." messageId="msg-2" isLastMessage {...props} />
    </Theme>,
  );

/** What ⋯ offers, by name: none when the row has no ⋯. */
const moreItems = () => {
  const more = screen.queryByTestId('answer-more');
  if (!more) return [];
  fireEvent.keyDown(more, { key: 'Enter' });
  return screen.getAllByRole('menuitem').map((m) => m.textContent);
};
const offersRating = (items: Array<string | null>) => items.includes('chat.like') && items.includes('chat.dislike');

afterEach(cleanup);

beforeEach(() => {
  h.slot.convId = 'conv-1';
  h.slot.threadAgentId = undefined;
  h.slot.isOwner = true;
});

describe('message actions on a shared agent chat (read-only for recipients)', () => {
  it('offers the owner rating and regenerate on their agent chat', () => {
    h.slot.threadAgentId = 'agent-7';
    renderActions();
    const items = moreItems();
    expect(offersRating(items)).toBe(true);
    expect(items).toContain('chat.regenerate');
  });

  it('offers neither rating nor regenerate to a recipient of an agent chat', () => {
    h.slot.threadAgentId = 'agent-7';
    h.slot.isOwner = false;
    renderActions();
    const items = moreItems();
    expect(offersRating(items)).toBe(false);
    expect(items).not.toContain('chat.regenerate');
    expect(screen.queryByLabelText('chat.fork')).toBeNull();
  });

  it('still lets a recipient copy the answer', () => {
    h.slot.threadAgentId = 'agent-7';
    h.slot.isOwner = false;
    renderActions();
    expect(document.querySelector('[data-icon="content_copy"]')).not.toBeNull();
    // BGUI8-FU-4: the icon-only button has a name (axe button-name).
    expect(document.querySelector('[data-icon="content_copy"]')?.closest('button')?.getAttribute('aria-label')).toBeTruthy();
  });

  it('keeps rating and regenerate while ownership is still loading', () => {
    h.slot.threadAgentId = 'agent-7';
    h.slot.isOwner = null;
    renderActions();
    const items = moreItems();
    expect(offersRating(items)).toBe(true);
    expect(items).toContain('chat.regenerate');
  });

  it('keeps rating for a recipient of a plain chat, which the server allows, but hides regenerate, which it refuses', () => {
    h.slot.isOwner = false;
    renderActions();
    const items = moreItems();
    expect(offersRating(items)).toBe(true);
    expect(items).not.toContain('chat.regenerate');
  });
});

describe('message actions copy answer', () => {
  const copyAsText = async () => {
    renderActions();
    fireEvent.click(document.querySelector('[data-icon="content_copy"]')!.closest('button')!);
    fireEvent.click(await screen.findByText('chat.onlyTextWithoutCitations'));
  };

  beforeEach(() => {
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.mocked(toast.error).mockClear();
  });

  it('says so when the clipboard is unavailable', async () => {
    vi.stubGlobal('navigator', { userAgent: 'test', clipboard: undefined });
    await copyAsText();
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('chat.copyFailed'));
    expect(screen.queryByText('chat.copiedAsText')).toBeNull();
  });

  it('takes every reply of the answer in order, each with its own sources', async () => {
    const maps = (url: string, name: string) =>
      buildCitationMapsFromStreaming([
        { content: 'c', chunkIndex: 1, citationType: 'web|url', metadata: { recordId: url, recordName: name, webUrl: url } } as never,
      ]);
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('navigator', { userAgent: 'test', clipboard: { writeText } });
    renderActions({
      content: 'Later [1].',
      citationMaps: maps('https://b.example/late', 'Late'),
      earlierAnswers: [{ text: 'First [1].', citationMaps: maps('https://a.example/early', 'Early') }],
    });
    const copy = async (item: string) => {
      fireEvent.click(document.querySelector('[data-icon="content_copy"]')!.closest('button')!);
      fireEvent.click(await screen.findByText(item));
    };
    await copy('chat.onlyTextWithoutCitations');
    await waitFor(() => expect(writeText).toHaveBeenLastCalledWith('First.\n\nLater.'));
    await copy('chat.markdownWithCitations');
    await waitFor(() =>
      expect(writeText).toHaveBeenLastCalledWith('First [Early](https://a.example/early).\n\nLater [Late](https://b.example/late).'),
    );
  });

  it('keeps the empty line between two replies when the second starts with a source marker', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('navigator', { userAgent: 'test', clipboard: { writeText } });
    renderActions({ content: '[1] Second reply.', earlierAnswers: [{ text: 'First reply.' }] });
    fireEvent.click(document.querySelector('[data-icon="content_copy"]')!.closest('button')!);
    fireEvent.click(await screen.findByText('chat.onlyTextWithoutCitations'));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('First reply.\n\nSecond reply.'));
  });

  it('confirms a copy that worked, with no error', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('navigator', { userAgent: 'test', clipboard: { writeText } });
    await copyAsText();
    expect((await screen.findAllByText('chat.copiedAsText')).length).toBeGreaterThan(0);
    expect(writeText).toHaveBeenCalledTimes(1);
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("copies a source's link with this server's address in front, and a web link as it is", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('navigator', { userAgent: 'test', clipboard: { writeText } });
    const citationMaps = {
      citationsOrder: { 1: 'c1', 2: 'c2' },
      citations: {
        c1: { recordName: 'handbook.pdf', webUrl: '/record/r-1' },
        c2: { recordName: 'news.html', webUrl: 'https://example.com/news' },
      },
    } as never;
    render(<Theme><MessageActions content="Economy only. [1][2]" messageId="msg-1" citationMaps={citationMaps} /></Theme>);
    fireEvent.click(document.querySelector('[data-icon="content_copy"]')!.closest('button')!);
    fireEvent.click(await screen.findByText('chat.markdownWithCitations'));
    expect(writeText).toHaveBeenCalledWith(
      `Economy only. [handbook](${window.location.origin}/record/r-1)[news](https://example.com/news)`,
    );
  });
});

describe('message actions copy what the answer shows', () => {
  const maps = {
    citationsOrder: { 1: 'c1', 2: 'c2', 3: 'c3' },
    citations: {
      c1: { recordName: 'news.html', webUrl: 'https://example.com/news' },
      // A collection's file has no address to give.
      c2: { recordName: 'Product roadmap.txt', webUrl: '/record/r-2', hideWeburl: true },
      // A source this reader can't open: only its number came.
      c3: { recordName: '', hideWeburl: true, unavailable: true },
    },
  } as never;
  const copyOf = async (content: string, choice: string) => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('navigator', { userAgent: 'test', clipboard: { writeText } });
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
    render(<Theme><MessageActions content={content} messageId="msg-1" citationMaps={maps} /></Theme>);
    fireEvent.click(document.querySelector('[data-icon="content_copy"]')!.closest('button')!);
    fireEvent.click(await screen.findByText(choice));
    cleanup();
    return writeText.mock.calls[0][0] as string;
  };

  afterEach(() => vi.unstubAllGlobals());

  it('leaves code as it is written, in both choices, whatever numbers it holds', async () => {
    const code = '```js\nconst first = rows[1];\nconst none = items[0] ** 2;\n```';
    const answer = `Run \`items[0] = rows[2]\` [1]:\n\n${code}`;
    expect(await copyOf(answer, 'chat.markdownWithCitations')).toBe(
      `Run \`items[0] = rows[2]\` [news](https://example.com/news):\n\n${code}`,
    );
    expect(await copyOf(answer, 'chat.onlyTextWithoutCitations')).toBe(
      'Run items[0] = rows[2]:\n\nconst first = rows[1];\nconst none = items[0] ** 2;',
    );
  });

  it('keeps a number that is no citation of the answer', async () => {
    expect(await copyOf('Sales [2024] rose [1].', 'chat.markdownWithCitations')).toBe('Sales [2024] rose [news](https://example.com/news).');
    expect(await copyOf('Sales [2024] rose [1].', 'chat.onlyTextWithoutCitations')).toBe('Sales [2024] rose.');
  });

  it('names a source that has no address, and leaves no gap for one the reader cannot open', async () => {
    expect(await copyOf('It is **Maple** [2]. It ships [3].', 'chat.markdownWithCitations')).toBe('It is **Maple** [Product roadmap]. It ships.');
  });
});

describe('message actions footer names only the model', () => {
  const renderWith = (parts?: { type: 'tool_call'; toolName: string }[]) =>
    render(
      <Theme>
        <MessageActions
          content="Answer"
          messageId="msg-3"
          modelInfo={{ chatMode: 'agent', modelName: 'gpt-test' } as never}
          parts={parts as never}
        />
      </Theme>,
    );

  it('shows the model and no search or mode label', () => {
    renderWith([{ type: 'tool_call', toolName: 'retrieval.search_internal_knowledge' }]);
    expect(screen.getByText('gpt-test')).toBeTruthy();
    expect(screen.queryByText('chat.answerMode.internalSearch')).toBeNull();
    expect(screen.queryByText('Agent')).toBeNull();
  });
});
