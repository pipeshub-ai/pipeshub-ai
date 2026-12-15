import type {
  ConversationRepository,
  HarnessSessionRow,
  MessageDto,
} from '../../../../libs/repositories/conversation/types';
import {
  ingestsParts,
  PART_MESSAGE_TYPES,
  PartPoisonError,
  registrationOf,
  type PartRegistration,
} from '../../domain/memory-parts';
import type { PartRegistry, StoredHolder } from '../../ports/part-registry';

/** The conversation reads the parts layer makes: no write, no memory concept on that side. */
export type PartSourceStore = Pick<
  ConversationRepository,
  'findHarnessSession' | 'listMessages' | 'findMessage' | 'currentPartVersions'
>;

/** A change naming at most this many rows reads just those; more, or none, re-reads the whole conversation. */
const TARGETED_MAX = 50;
const PAGE = 200;

export interface PartSyncReport {
  put: number;
  removed: number;
  /** Holders whose state (memory-off, cached container) changed. */
  restated: number;
}

const EMPTY: PartSyncReport = { put: 0, removed: 0, restated: 0 };

const firedBy = (metadata: unknown): boolean => {
  if (metadata instanceof Map) return metadata.get('origin') != null;
  return (
    metadata !== null &&
    typeof metadata === 'object' &&
    (metadata as Record<string, unknown>)['origin'] != null
  );
};

interface SessionState {
  live: boolean;
  durable: boolean;
  temporary: boolean;
  fired: boolean;
  memoryOff: boolean;
  ownerId: string;
  projectId: string | null;
  agentKey: string | null;
}

const sessionState = (row: HarnessSessionRow): SessionState => ({
  live: row.session.isDeleted !== true,
  durable: row.harnessVersion === 'durable-v1',
  temporary: row.session.isTemporary === true,
  fired: firedBy(row.session.metadata),
  memoryOff: row.memoryOff === true,
  ownerId: row.session.userId,
  projectId: row.session.projectId ?? null,
  agentKey: row.session.agentKey ?? null,
});

/** One conversation to bring in line: the rows a change named, or all of them. */
export interface PartSyncTarget {
  sessionId: string;
  messageIds?: readonly string[];
}

/** What a batch did to each conversation: its report, or the content its own code could not process (parked). */
export type PartSyncOutcome =
  | { sessionId: string; report: PartSyncReport }
  | { sessionId: string; poison: PartPoisonError };

/**
 * Brings the registry's rows for conversations in line with the conversation store, as it is now. A change row only
 * says where to look: what is registered is always read again from the store, and what is compared is the content
 * hash, never (message id, revision) alone, so a change seen twice, late or out of order, or one never seen, ends in
 * the same rows. Gone means the store says so: a holder is removed only for a row the batched read no longer has live.
 *
 * Conversations are applied together (`syncMany`): their reads run side by side, the revisions are one batched read,
 * and every holder written is one write (two bulk statements), whatever the count.
 */
export class PartIngestion {
  constructor(
    private readonly conversations: PartSourceStore,
    private readonly registry: PartRegistry,
    /**
     * Of these authors, the ones erased (a deleted person). Their words that another member's conversation keeps are
     * left out of the registry, and a holder of theirs is removed: a sync that read them before the erasure and wrote
     * after it is undone by the next pass. It throws when it cannot tell (an outage is not an absence).
     */
    private readonly erasedAuthors: (
      orgId: string,
      authorIds: readonly string[],
    ) => Promise<ReadonlySet<string>> = () => Promise.resolve(new Set()),
  ) {}

  async syncSession(
    orgId: string,
    sessionId: string,
    messageIds?: readonly string[],
  ): Promise<PartSyncReport> {
    const [outcome] = await this.syncMany(orgId, [{ sessionId, messageIds }]);
    if (outcome === undefined) return EMPTY;
    if ('poison' in outcome) throw outcome.poison;
    return outcome.report;
  }

  /** Conversations of one org, each at most once. A store failure fails the whole batch; poison only its own. */
  async syncMany(
    orgId: string,
    targets: readonly PartSyncTarget[],
  ): Promise<PartSyncOutcome[]> {
    const sessionIds = targets.map((t) => t.sessionId);
    const [rows, held] = await Promise.all([
      Promise.all(
        sessionIds.map((id) =>
          this.conversations.findHarnessSession(id, orgId),
        ),
      ),
      this.registry.holdersOfSessions(orgId, sessionIds),
    ]);
    const holdersOf = new Map<string, StoredHolder[]>(
      sessionIds.map((id) => [id, []]),
    );
    for (const h of held) holdersOf.get(h.sessionId)?.push(h);

    const outcomes: PartSyncOutcome[] = [];
    const work: Array<{
      target: PartSyncTarget;
      state: SessionState;
      holders: StoredHolder[];
      targeted: boolean;
      restated: number;
      messages: MessageDto[];
    }> = [];
    await Promise.all(
      targets.map(async (target, index) => {
        const row = rows[index] ?? null;
        const state = row === null ? null : sessionState(row);
        const holders = holdersOf.get(target.sessionId) ?? [];
        if (state === null || !ingestsParts(state)) {
          const removed =
            holders.length === 0
              ? 0
              : await this.registry.removeHolders(orgId, target.sessionId);
          outcomes.push({
            sessionId: target.sessionId,
            report: { ...EMPTY, removed },
          });
          return;
        }
        const behind = holders.some(
          (h) =>
            h.suspended !== state.memoryOff ||
            h.projectId !== state.projectId ||
            h.agentKey !== state.agentKey,
        );
        const restated = behind
          ? await this.registry.setSessionState(orgId, target.sessionId, {
              suspended: state.memoryOff,
              projectId: state.projectId,
              agentKey: state.agentKey,
            })
          : 0;
        // Memory-off: what was registered is suspended, nothing new is registered; an erased member's holders go.
        if (state.memoryOff) {
          const erased =
            holders.length === 0
              ? new Set<string>()
              : await this.erasedAuthors(orgId, [
                  ...new Set(holders.map((h) => h.authorId)),
                ]);
          const theirs = holders
            .filter((h) => erased.has(h.authorId))
            .map((h) => h.messageId);
          const removed =
            theirs.length === 0
              ? 0
              : await this.registry.removeHolders(
                  orgId,
                  target.sessionId,
                  theirs,
                );
          outcomes.push({
            sessionId: target.sessionId,
            report: { ...EMPTY, restated, removed },
          });
          return;
        }
        const ids = target.messageIds;
        const targeted =
          ids !== undefined && ids.length > 0 && ids.length <= TARGETED_MAX;
        const messages = targeted
          ? await this.read(orgId, target.sessionId, ids)
          : await this.readAll(orgId, target.sessionId);
        work.push({ target, state, holders, targeted, restated, messages });
      }),
    );
    if (work.length === 0) return outcomes;

    const versions = new Map(
      (
        await this.conversations.currentPartVersions(
          orgId,
          work.flatMap((w) => w.messages.map((m) => m._id)),
        )
      )
        .filter((v) => !v.removed)
        .map((v) => [`${v.sessionId}:${v.messageId}`, v]),
    );
    const registrations: PartRegistration[] = [];
    const ready: Array<(typeof work)[number] & { put: PartRegistration[] }> =
      [];
    for (const w of work) {
      const sessionId = w.target.sessionId;
      const authors = new Map(w.holders.map((h) => [h.messageId, h.authorId]));
      try {
        const put: PartRegistration[] = [];
        for (const message of w.messages) {
          const version = versions.get(`${sessionId}:${message._id}`);
          if (version === undefined) continue;
          // The text read with its revision, not the row read before it: an edit between the two reads would
          // otherwise register the older text at the newer revision.
          const { parts: _parts, ...rest } = message;
          const registration = registrationOf(
            sessionId,
            w.state.ownerId,
            {
              ...rest,
              messageId: message._id,
              content: version.content,
              ...(version.parts !== undefined ? { parts: version.parts } : {}),
            },
            {
              contentRev: version.contentRev,
              suspended: false,
              projectId: w.state.projectId,
              agentKey: w.state.agentKey,
              registeredAuthor: authors.get(message._id),
            },
          );
          if (registration !== null) put.push(registration);
        }
        registrations.push(...put);
        ready.push({ ...w, put });
      } catch (error) {
        if (!(error instanceof PartPoisonError)) throw error;
        outcomes.push({ sessionId, poison: error });
      }
    }
    const erased =
      registrations.length === 0
        ? new Set<string>()
        : await this.erasedAuthors(orgId, [
            ...new Set(registrations.map((r) => r.part.authorId)),
          ]);
    const leftOut = new Map<string, string[]>();
    if (erased.size > 0) {
      for (const w of ready) {
        leftOut.set(
          w.target.sessionId,
          w.put
            .filter((r) => erased.has(r.part.authorId))
            .map((r) => r.holder.messageId),
        );
        w.put = w.put.filter((r) => !erased.has(r.part.authorId));
      }
    }
    await this.registry.putHolders(
      orgId,
      ready.flatMap((w) => w.put),
      ready.flatMap((w) => w.holders),
    );
    // The put carries the state its session read saw. A move, memory switch or delete committed since then is read
    // again here and written over it (state only), so a stale put never stands; its own change's sync re-reads too.
    await Promise.all(
      ready
        .filter((w) => w.put.length > 0)
        .map(async (w) => {
          const sessionId = w.target.sessionId;
          const row = await this.conversations.findHarnessSession(
            sessionId,
            orgId,
          );
          const now = row === null ? null : sessionState(row);
          if (now === null || !ingestsParts(now)) {
            await this.registry.removeHolders(orgId, sessionId);
            w.put = [];
            return;
          }
          if (
            now.memoryOff ||
            now.projectId !== w.state.projectId ||
            now.agentKey !== w.state.agentKey
          )
            await this.registry.setSessionState(orgId, sessionId, {
              suspended: now.memoryOff,
              projectId: now.projectId,
              agentKey: now.agentKey,
            });
        }),
    );

    await Promise.all(
      ready.map(async (w) => {
        const sessionId = w.target.sessionId;
        const put = new Set(w.put.map((r) => r.holder.messageId));
        const candidates = (
          w.targeted
            ? (w.target.messageIds ?? [])
            : w.holders.map((h) => h.messageId)
        ).filter((id) => !put.has(id));
        const erasedHere = new Set(leftOut.get(sessionId) ?? []);
        const gone = [
          ...(await this.goneOf(
            orgId,
            sessionId,
            candidates.filter((id) => !erasedHere.has(id)),
          )),
          ...w.holders
            .filter((h) => erasedHere.has(h.messageId))
            .map((h) => h.messageId),
        ];
        const removed =
          gone.length === 0
            ? 0
            : await this.registry.removeHolders(orgId, sessionId, gone);
        outcomes.push({
          sessionId,
          report: { put: w.put.length, removed, restated: w.restated },
        });
      }),
    );
    return outcomes;
  }

  /** Of `ids`, the rows the store no longer has live in this conversation (deleted, retired, or never a part). */
  private async goneOf(
    orgId: string,
    sessionId: string,
    ids: readonly string[],
  ): Promise<string[]> {
    if (ids.length === 0) return [];
    const live = new Set(
      (await this.conversations.currentPartVersions(orgId, ids))
        .filter((v) => !v.removed && v.sessionId === sessionId)
        .map((v) => v.messageId),
    );
    const parts = new Set(
      (
        await this.read(
          orgId,
          sessionId,
          ids.filter((id) => live.has(id)),
        )
      )
        .filter((m) => PART_MESSAGE_TYPES.includes(m.messageType))
        .map((m) => m._id),
    );
    return ids.filter((id) => !parts.has(id));
  }

  private async read(
    orgId: string,
    sessionId: string,
    ids: readonly string[],
  ): Promise<MessageDto[]> {
    const found = await Promise.all(
      [...new Set(ids)].map((id) =>
        this.conversations.findMessage(sessionId, orgId, id),
      ),
    );
    return found.filter((m): m is MessageDto => m !== null);
  }

  private async readAll(
    orgId: string,
    sessionId: string,
  ): Promise<MessageDto[]> {
    const all: MessageDto[] = [];
    let afterSeq: number | undefined;
    for (;;) {
      const page = await this.conversations.listMessages(sessionId, {
        orgId,
        limit: PAGE,
        messageTypes: PART_MESSAGE_TYPES,
        ...(afterSeq !== undefined ? { afterSeq } : {}),
      });
      all.push(...page.map((row) => row.dto));
      const last = page.at(-1);
      if (page.length < PAGE || last === undefined) return all;
      afterSeq = last.dto.seq;
    }
  }
}
