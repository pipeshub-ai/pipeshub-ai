/**
 * ADR-MEM-03 D4: what a person deleted, remembered without its words, so the same fact proposed again waits for
 * them instead of coming back on its own.
 */
import { createHash } from 'crypto';
import type { MemoryEntry, MemoryScope } from './memory';

export interface MemoryTombstone {
  orgId: string;
  /** SHA-256 of the owner, the scope, the conversation and the memory's normalised key: never the text. */
  tombstoneId: string;
  ownerId: string;
  scope: Extract<MemoryScope, 'user' | 'session'>;
  /** The conversation a session-scope memory belonged to; null for a user memory. */
  sessionId: string | null;
  buriedAt: number;
  /**
   * Every memory whose deletion buried it (ADR-MEM-04): accepting one of them on review never lifts it, so a delete
   * racing the acceptance keeps its tombstone, however many memories of the same fact are deleted at once. Empty for a
   * tombstone buried before they were recorded.
   */
  memoryIds: string[];
}

/**
 * The memory as one sentence whatever its case, spacing, quotes or sentence punctuation, never the symbols of a
 * name (`C++`, `C#`, `Node.js`): the same rule as ADR-MEM-02's duplicate check (`memory_extraction._key`).
 */
export function memoryKey(content: string): string {
  const plain = content
    .normalize('NFKC')
    .toLowerCase()
    .replace(/["'`“”‘’()[\]]/g, ' ');
  return plain
    .replace(/[.,;:!?…]+(?=\s|$)/g, ' ')
    .split(/\s+/)
    .filter((word) => word.length > 0)
    .join(' ');
}

type Buriable = Pick<
  MemoryEntry,
  'ownerId' | 'scope' | 'sessionId' | 'content'
>;

/** The tombstone id `entry` would have; null for an agent memory, which a person's deletion never buries. */
export function tombstoneIdOf(entry: Buriable): string | null {
  if (entry.scope === 'agent') return null;
  const session = entry.scope === 'session' ? (entry.sessionId ?? '') : '';
  return createHash('sha256')
    .update(
      [entry.ownerId, entry.scope, session, memoryKey(entry.content)].join(
        '\u0000',
      ),
    )
    .digest('hex');
}

export function tombstoneFor(
  entry: Buriable &
    Pick<MemoryEntry, 'orgId'> &
    Partial<Pick<MemoryEntry, 'memoryId'>>,
  now: number,
): MemoryTombstone | null {
  const tombstoneId = tombstoneIdOf(entry);
  if (tombstoneId === null || entry.scope === 'agent') return null;
  return {
    orgId: entry.orgId,
    tombstoneId,
    ownerId: entry.ownerId,
    scope: entry.scope,
    sessionId: entry.scope === 'session' ? entry.sessionId : null,
    buriedAt: now,
    memoryIds: entry.memoryId === undefined ? [] : [entry.memoryId],
  };
}
