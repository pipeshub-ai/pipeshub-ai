import type { ConversationRepository } from '../../../../libs/repositories/conversation/types';
import {
  indexLive,
  indexVersionOf,
  MEMORY_FEED_PAGE,
  MEMORY_ITEMS_PAGE,
  type IndexedPart,
} from '../../domain/memory-index';
import { authorOfPartition, contentKeyOf } from '../../domain/memory-parts';
import type { FeedPage, MemoryIndexFeed } from '../../ports/memory-index-feed';
import type { PartRegistry } from '../../ports/part-registry';

export interface PartitionListing {
  /** The feed's sequence when the listing was read: what a watermark of a full pass may move to. */
  seq: number;
  versions: Record<string, string>;
  nextCursor: string | null;
}

export interface MemoryIndexAuthorityDeps {
  registry: Pick<
    PartRegistry,
    'byContentKeys' | 'contentKeysOf' | 'partitionsAfter' | 'orgs'
  >;
  conversations: Pick<ConversationRepository, 'currentPartVersions'>;
  feed: Pick<MemoryIndexFeed, 'seq' | 'since' | 'orgs'>;
  /** Of these authors, the erased ones; throws when it cannot tell. */
  erasedAuthors: (
    orgId: string,
    authorIds: readonly string[],
  ) => Promise<ReadonlySet<string>>;
  /** Whether the org is no longer active (deleted, or without a record); throws when it cannot tell. */
  orgDeleted: (orgId: string) => Promise<boolean>;
  /** The orgs whose own record says deleted; throws when it cannot list them all. */
  deletedOrgs: () => Promise<string[]>;
}

/**
 * The memory index's authority (design 3.9): what the projector must hold, read fresh from the parts registry and the
 * conversation store on every call. Every read that fails throws: an outage is never read as "no part". A content is
 * given only when a conversation still holds it with memory on and its text, read now, is the text its key names; a
 * content whose message was rewritten since is absent until the registry catches up and marks it again.
 */
export class MemoryIndexAuthority {
  constructor(private readonly deps: MemoryIndexAuthorityDeps) {}

  async read(
    orgId: string,
    partitionKey: string,
    itemIds: readonly string[],
  ): Promise<IndexedPart[]> {
    if (authorOfPartition(partitionKey) === null || itemIds.length === 0)
      return [];
    await this.refuseDeleted(orgId);
    const rows = (
      await this.deps.registry.byContentKeys(
        orgId,
        itemIds.slice(0, MEMORY_ITEMS_PAGE),
      )
    ).filter((row) => row.partitionKey === partitionKey && indexLive(row));
    const messageIds = [
      ...new Set(
        rows.flatMap((row) =>
          row.holders.filter((h) => !h.suspended).map((h) => h.messageId),
        ),
      ),
    ];
    const versions =
      messageIds.length === 0
        ? []
        : await this.deps.conversations.currentPartVersions(orgId, messageIds);
    const byMessage = new Map(versions.map((v) => [v.messageId, v]));
    const out: IndexedPart[] = [];
    for (const row of rows) {
      const text = row.holders
        .filter((h) => !h.suspended)
        .map((h) => byMessage.get(h.messageId))
        .find(
          (v) =>
            v !== undefined &&
            !v.removed &&
            v.session.live &&
            v.session.memoryOn &&
            v.content.length > 0 &&
            contentKeyOf({
              authorId: row.authorId,
              speaker: row.speaker,
              saidAt: row.saidAt,
              text: v.content,
            }) === row.contentKey,
        )?.content;
      if (text === undefined) continue;
      out.push({
        itemId: row.contentKey,
        version: indexVersionOf(row),
        text,
        speaker: row.speaker,
        saidAt: row.saidAt,
        origins: row.origins,
      });
    }
    return out;
  }

  /**
   * For a pass that was already running when its org was deleted. Refused, not answered with nothing: the pass would
   * record that the org has no part, and a restored org would stay unindexed.
   */
  private async refuseDeleted(orgId: string): Promise<void> {
    if (await this.deps.orgDeleted(orgId))
      throw new Error('the org is deleted: its parts are not for the index');
  }

  /**
   * For a deleted org nothing ever changed, although its chats are still stored: the projector then does nothing for a
   * wake-up that arrives late, and does not index again what its round deleted.
   */
  async changes(
    orgId: string,
    partitionKey: string,
    after: number,
  ): Promise<FeedPage | null> {
    if (await this.deps.orgDeleted(orgId)) return { seq: 0, contentKeys: [] };
    return this.deps.feed.since(orgId, partitionKey, after, MEMORY_FEED_PAGE);
  }

  /** One page of the partition's live contents and their versions, in key order after `cursor`. */
  async list(
    orgId: string,
    partitionKey: string,
    cursor: string | null,
    limit: number,
  ): Promise<PartitionListing> {
    await this.refuseDeleted(orgId);
    const page = Math.min(Math.max(limit, 1), MEMORY_ITEMS_PAGE);
    // Before the listing: changes after it are past this sequence, so the projector's next catch-up reads them.
    const seq = await this.deps.feed.seq(orgId, partitionKey);
    const keys = await this.deps.registry.contentKeysOf(
      orgId,
      partitionKey,
      cursor,
      page,
    );
    const rows =
      keys.length === 0
        ? []
        : await this.deps.registry.byContentKeys(orgId, keys);
    const versions: Record<string, string> = {};
    for (const row of rows)
      if (row.partitionKey === partitionKey && indexLive(row))
        versions[row.contentKey] = indexVersionOf(row);
    return {
      seq,
      versions,
      nextCursor: keys.length < page ? null : (keys[keys.length - 1] ?? null),
    };
  }

  /** Every partition of the org that holds a content. */
  async partitions(orgId: string): Promise<string[]> {
    const out: string[] = [];
    for (let after: string | null = null; ;) {
      const page = await this.deps.registry.partitionsAfter(
        orgId,
        after,
        MEMORY_ITEMS_PAGE,
      );
      out.push(...page);
      if (page.length < MEMORY_ITEMS_PAGE) return out;
      after = page[page.length - 1] ?? null;
    }
  }

  /** Of these partitions, those whose owner still exists (the projector sweeps the others). */
  async existing(
    orgId: string,
    partitionKeys: readonly string[],
  ): Promise<string[]> {
    const authors = new Map<string, string>();
    for (const key of partitionKeys) {
      const author = authorOfPartition(key);
      if (author !== null) authors.set(key, author);
    }
    if (authors.size === 0) return [];
    const erased = await this.deps.erasedAuthors(orgId, [
      ...new Set(authors.values()),
    ]);
    return [...authors]
      .filter(([, author]) => !erased.has(author))
      .map(([key]) => key);
  }

  /**
   * The orgs the projector's round covers: those the parts registry holds contents of, and those the feed ever marked a
   * change for. An org whose last conversation went is only in the feed, and its points still have to go.
   */
  async orgs(): Promise<string[]> {
    const [held, marked] = await Promise.all([
      this.deps.registry.orgs(),
      this.deps.feed.orgs(),
    ]);
    return [...new Set([...held, ...marked])].sort();
  }

  /** The orgs the projector deletes every entry of. An org is here by its own deleted record, never for being absent. */
  deletedOrgs(): Promise<string[]> {
    return this.deps.deletedOrgs();
  }
}
