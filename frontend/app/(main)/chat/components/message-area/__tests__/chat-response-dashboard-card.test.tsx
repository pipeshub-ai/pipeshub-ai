import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import { useChatStore } from '@/chat/store';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('@/app/(main)/workspace/mcp-servers/api', () => ({ McpServersApi: {} }));
vi.mock('../render-slot', async (importOriginal) => ({ ...(await importOriginal<object>()), useRenderSlotId: () => 'slot-1' }));
const api = vi.hoisted(() => ({ preview: vi.fn(() => new Promise(() => {})) }));
vi.mock('@/app/(main)/dashboards/api', () => ({ DashboardsApi: api }));

import { ChatResponse } from '../chat-response';

const TITLE = 'Late tickets';
const PARTS = [
  { type: 'text', content: 'Here it is.', isFinal: true },
  { type: 'dashboard_proposal', proposalId: 'dpr_1', definition: { schemaVersion: 1, title: TITLE, queries: {}, tiles: [] } },
] as never;

beforeEach(() => {
  installBrowserShims();
  useFeatureFlagsStore.setState({ flags: { ENABLE_DASHBOARDS: true }, readFailed: false });
});
afterEach(() => {
  cleanup();
  api.preview.mockClear();
  useChatStore.setState({ activeSlotId: null, slots: {} });
});

describe('the card of a suggested dashboard under an answer', () => {
  it.each([[true, 1], [false, 0]])('stands under the reader\u2019s own answer and under nobody else\u2019s (own chat: %s)', (isOwner, cards) => {
    useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { isStreaming: false, convId: 'conv-1', isOwner } } as never });
    renderInTheme(<ChatResponse question="Show it" answer="Here it is." messageId="msg-1" isLastMessage persistedParts={PARTS} />);
    expect(screen.queryAllByRole('region', { name: TITLE })).toHaveLength(cards);
    expect(api.preview).toHaveBeenCalledTimes(cards);
  });
});
