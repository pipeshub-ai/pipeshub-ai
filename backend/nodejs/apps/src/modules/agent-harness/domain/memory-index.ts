/**
 * The memory index's side of the parts layer (MEM-V2 V1.3): which contents a write changed, what the projector is
 * given for a content, and its wake-up. The projector (Python, `app/modules/memory_index/`) reads these through the
 * worker-only routes; a wake-up names a partition only, never a content or its text.
 */
import { BrokerTopic } from '../../../libs/types/messaging.types';
import type { NewOutboxEvent } from '../../../libs/repositories/outbox/types';
import type { PartOriginRange, PartRow, PartSpeaker } from './memory-parts';
import { partHashOf, partitionKeyOf } from './memory-parts';
import type { StoredHolder } from '../ports/part-registry';
import type { FeedHead, FeedPage } from '../ports/memory-index-feed';

/** The `eventType` of a projector wake-up (`app/modules/memory_index/wakeup.py`). */
export const MEMORY_INDEX_WAKE = 'memory_index.changed';

/** Contents one feed read returns at most; more and the projector reconciles the partition whole. */
export const MEMORY_FEED_PAGE = 1000;
/** Contents one item read or listing page takes at most. */
export const MEMORY_ITEMS_PAGE = 500;

/** One content as the projector indexes it: the text is read from the conversation store, never kept here. */
export interface IndexedPart {
  itemId: string;
  version: string;
  text: string;
  speaker: PartSpeaker;
  /** When it was said, epoch ms UTC. */
  saidAt: number;
  origins: PartOriginRange[];
}

/** A content is live for the index while some conversation holds it with memory on. */
export const indexLive = (row: PartRow): boolean =>
  row.holders.length > 0 && !row.suspended;

/**
 * What the index holds of a content changes only with its origins: its key already names its author, speaker, time
 * and text.
 */
export const indexVersionOf = (row: PartRow): string =>
  partHashOf(['mi1', row.contentKey, row.origins]).slice(0, 16);

/**
 * The contents whose holders a write changed, by partition: a holder added, removed, moved to other words, or
 * suspended or resumed. Each side's content is named, so the projector reads both again.
 */
export function changedContents(
  before: readonly StoredHolder[],
  after: readonly StoredHolder[],
): Map<string, string[]> {
  const id = (h: StoredHolder): string => `${h.sessionId}\u0000${h.messageId}`;
  const was = new Map(before.map((h) => [id(h), h]));
  const now = new Map(after.map((h) => [id(h), h]));
  const out = new Map<string, Set<string>>();
  const add = (h: StoredHolder | undefined): void => {
    if (h === undefined) return;
    const partition = partitionKeyOf(h.authorId);
    const keys = out.get(partition) ?? new Set<string>();
    keys.add(h.contentKey);
    out.set(partition, keys);
  };
  for (const key of new Set([...was.keys(), ...now.keys()])) {
    const b = was.get(key);
    const a = now.get(key);
    if (
      b !== undefined &&
      a !== undefined &&
      b.contentKey === a.contentKey &&
      b.suspended === a.suspended &&
      b.authorId === a.authorId
    )
      continue;
    add(b);
    add(a);
  }
  return new Map([...out].map(([p, keys]) => [p, [...keys].sort()]));
}

/** The outbox row of a wake-up: signed under `payload.orgId` by the dispatcher, keyed by partition. */
export function memoryIndexWakeUp(
  orgId: string,
  partitionKey: string,
  now: Date = new Date(),
): NewOutboxEvent {
  return {
    topic: BrokerTopic.MEMORY_INDEX_EVENTS,
    key: partitionKey,
    orderingKey: `memory-index:${orgId}:${partitionKey}`,
    value: JSON.stringify({
      eventType: MEMORY_INDEX_WAKE,
      payload: { orgId, partitionKey },
    }),
    headers: { eventType: MEMORY_INDEX_WAKE },
    status: 'pending',
    attempts: 0,
    nextAttemptAt: now,
  };
}

const PAGE_TRIES = 3;

/**
 * `since` over two reads that do not share a snapshot (PostgreSQL read committed, MongoDB): the head is read again after
 * the contents, and a page whose head moved meanwhile is read again. A mark that moved a content past the head between
 * the two reads would otherwise leave it out of a page that claims that head. Still moving after a few tries: null.
 */
export async function pageAsOf(
  after: number,
  limit: number,
  readHead: () => Promise<FeedHead>,
  readContents: (
    after: number,
    seq: number,
    limit: number,
  ) => Promise<string[]>,
): Promise<FeedPage | null> {
  for (let attempt = 0; attempt < PAGE_TRIES; attempt += 1) {
    const { seq, floor } = await readHead();
    if (after < floor || after > seq) return null;
    if (after === seq) return { seq, contentKeys: [] };
    const contentKeys = await readContents(after, seq, limit + 1);
    if ((await readHead()).seq !== seq) continue;
    if (contentKeys.length > limit) return null;
    return { seq, contentKeys: [...contentKeys].sort() };
  }
  return null;
}
