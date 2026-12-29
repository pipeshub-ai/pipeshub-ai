import { describe, expect, it, vi } from 'vitest';
import type { TFunction } from 'i18next';

vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import type { KnowledgeHubNode } from '../../types';
import { getKbItemStatusLabel } from '../kb-list-view';

const WAIT_KEY = 'kb.indexingStatus.waitingForParsingCapacity';
const WAIT = 'Waiting for parsing capacity. Indexing continues automatically.';
const t = ((key: string, opts?: { done?: number; total?: number }) =>
  key === 'kb.indexingStatus.embeddingProgress' ? `Embedding ${opts?.done}/${opts?.total}` : key) as unknown as TFunction;

const node = (extra: Partial<KnowledgeHubNode>): KnowledgeHubNode => ({
  id: 'r1', name: 'a.pdf', nodeType: 'record', origin: 'COLLECTION', ...extra,
} as KnowledgeHubNode);

// The `t` stub answers with the key, so the translated wait text is the key, not the English sentence: neither may show.
const expectNoWaitText = (label: string): void => {
  expect(label).not.toContain(WAIT_KEY);
  expect(label).not.toContain('Waiting for parsing capacity');
};

describe('kb list status label, wait reason', () => {
  it('shows the wait reason on a queued record', () => {
    expect(getKbItemStatusLabel(node({ indexingStatus: 'QUEUED', reason: WAIT }), t))
      .toBe(`kb.indexingStatus.queued - ${WAIT_KEY}`);
  });

  it('shows it on an in-progress record without embed progress', () => {
    expect(getKbItemStatusLabel(node({ indexingStatus: 'IN_PROGRESS', reason: WAIT }), t))
      .toBe(`kb.indexingStatus.inProgress - ${WAIT_KEY}`);
  });

  it('keeps the embed progress when the record has it', () => {
    expect(getKbItemStatusLabel(node({ indexingStatus: 'IN_PROGRESS', reason: WAIT, embedDone: 2, embedTotal: 5 }), t))
      .toBe('Embedding 2/5');
  });

  // The list carries no retry time, so it cannot tell a wait from a requeue: a queued record shows whatever reason it has.
  it.each([
    "Waiting for this library's draft settings to settle before reading it. PipesHub tries again after 10:05 UTC.",
    'Its source is limiting how often PipesHub can read from it. PipesHub tries again after 10:05 UTC.',
    'Indexing hit a temporary problem and will retry automatically.',
  ])('shows the reason of a queued record: %s', (reason) => {
    expect(getKbItemStatusLabel(node({ indexingStatus: 'QUEUED', reason }), t))
      .toBe(`kb.indexingStatus.queued - ${reason}`);
  });

  it('shows a bare queued label when the reason is blank', () => {
    expect(getKbItemStatusLabel(node({ indexingStatus: 'QUEUED', reason: '  ' }), t)).toBe('kb.indexingStatus.queued');
  });

  it('hides other reasons on in-progress records', () => {
    expect(getKbItemStatusLabel(node({ indexingStatus: 'IN_PROGRESS', reason: 'other' }), t))
      .toBe('kb.indexingStatus.inProgress');
  });

  it('hides it on a completed record', () => {
    expect(getKbItemStatusLabel(node({ indexingStatus: 'COMPLETED', reason: WAIT }), t))
      .toBe('kb.indexingStatus.completed');
  });

  it.each(['EMPTY', 'PAUSED', 'SKIPPED', 'FAILED', 'NOT_STARTED', 'AUTO_INDEX_OFF'])(
    'never shows the wait text of a %s record',
    (status) => {
      expectNoWaitText(getKbItemStatusLabel(node({ indexingStatus: status, reason: WAIT }), t));
    },
  );

  it('never shows it for a collection item that is not a Knowledge Hub node', () => {
    expectNoWaitText(getKbItemStatusLabel({ id: 'r', name: 'a', status: 'failed', reason: WAIT } as never, t));
  });
});
