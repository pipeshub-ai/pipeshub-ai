import type {
  ConversationRepository,
  HarnessSessionRow,
  MessageDto,
  PartVersionDto,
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
/** The holders the end-of-sync check removed (a conversation deleted meanwhile), added to each report. */
function counted(
  outcomes: PartSyncOutcome[],
  removedAtEnd: ReadonlyMap<string, number>,
): PartSyncOutcome[] {
  for (const outcome of outcomes)
    if ('report' in outcome)
      outcome.report.removed += removedAtEnd.get(outcome.sessionId) ?? 0;
  return outcomes;
}

/** The session state a holder carries. */
interface HolderState {
  suspended: boolean;
  projectId: string | null;
  agentKey: string | null;
}

/** Writes one sync makes to catch up with a session or rows that keep changing under it, before it fails. */
const SETTLE_ATTEMPTS = 3;

/** A conversation kept changing under one sync: the sync fails and is tried again (a store answer, not poison). */
export class PartStateUnsettledError extends Error {
  constructor() {
    super('the conversation kept changing while its parts were written');
    this.name = 'PartStateUnsettledError';
  }
}

/** A row's registration from one read of it: its text, revision, time said and author all come from that read. */
const registrationFrom = (
  v: PartVersionDto,
  state: SessionState,
  registeredAuthor: string | undefined,
): PartRegistration | null =>
  registrationOf(
    v.sessionId,
    state.ownerId,
    {
      messageId: v.messageId,
      messageType: v.messageType,
      content: v.content,
      ...(v.parts !== undefined ? { parts: v.parts } : {}),
      ...(v.createdAt !== undefined ? { createdAt: v.createdAt } : {}),
      ...(v.senderId !== undefined ? { senderId: v.senderId } : {}),
      ...(v.authorUserId !== undefined ? { authorUserId: v.authorUserId } : {}),
      ...(v.requestedBy !== undefined ? { requestedBy: v.requestedBy } : {}),
      ...(v.foreignTurn === true ? { foreignTurn: true } : {}),
      ...(v.copied === true ? { copied: true } : {}),
      ...(v.metadata !== undefined ? { metadata: v.metadata } : {}),
    },
    {
      contentRev: v.contentRev,
      suspended: false,
      projectId: state.projectId,
      agentKey: state.agentKey,
      registeredAuthor,
    },
  );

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
    // The session state each conversation's holders were last written with by this sync: checked again at its end.
    const wrote = new Map<string, HolderState>();
    const work: Array<{
      target: PartSyncTarget;
      state: SessionState;
      holders: StoredHolder[];
      targeted: boolean;
      restated: number;
      messages: MessageDto[];
    }> = [];
    const read = await Promise.allSettled(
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
        const now: HolderState = {
          suspended: state.memoryOff,
          projectId: state.projectId,
          agentKey: state.agentKey,
        };
        const restated = behind
          ? await this.registry.setSessionState(orgId, target.sessionId, now)
          : 0;
        if (behind) wrote.set(target.sessionId, now);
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
    // One conversation that failed fails the batch, but only after the others checked the state they wrote.
    const failed = read.find(
      (r): r is PromiseRejectedResult => r.status === 'rejected',
    );
    if (failed !== undefined) {
      await this.settleAll(orgId, wrote);
      throw failed.reason;
    }
    if (work.length === 0) {
      return counted(outcomes, await this.settleAll(orgId, wrote));
    }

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
    /** Live rows that are not registered (no part, or an erased member's words): a holder of one goes. */
    const leftOut = new Map<string, string[]>();
    const ready: Array<(typeof work)[number] & { put: PartRegistration[] }> =
      [];
    for (const w of work) {
      const sessionId = w.target.sessionId;
      const authors = new Map(w.holders.map((h) => [h.messageId, h.authorId]));
      try {
        const put: PartRegistration[] = [];
        const noPart: string[] = [];
        for (const message of w.messages) {
          const version = versions.get(`${sessionId}:${message._id}`);
          if (version === undefined) continue;
          const registration = registrationFrom(
            version,
            w.state,
            authors.get(message._id),
          );
          if (registration !== null) put.push(registration);
          else noPart.push(message._id);
        }
        registrations.push(...put);
        leftOut.set(sessionId, noPart);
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
    if (erased.size > 0) {
      for (const w of ready) {
        leftOut
          .get(w.target.sessionId)
          ?.push(
            ...w.put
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
    const removedByReput = await this.reputMoved(orgId, ready);
    for (const w of ready)
      if (w.put.length > 0)
        wrote.set(w.target.sessionId, {
          suspended: false,
          projectId: w.state.projectId,
          agentKey: w.state.agentKey,
        });
    // Every state this sync wrote came from its own session read. A move, memory switch or delete committed since, or
    // a newer sync that finished before this one's write landed, is read again here and written over it.
    const gone = await this.settleAll(orgId, wrote);
    for (const w of ready) if (gone.has(w.target.sessionId)) w.put = [];

    await Promise.all(
      ready.map(async (w) => {
        const sessionId = w.target.sessionId;
        const put = new Set(w.put.map((r) => r.holder.messageId));
        const candidates = (
          w.targeted
            ? (w.target.messageIds ?? [])
            : w.holders.map((h) => h.messageId)
        ).filter((id) => !put.has(id));
        const leftOutHere = new Set(leftOut.get(sessionId) ?? []);
        const gone = [
          ...(await this.goneOf(
            orgId,
            sessionId,
            candidates.filter((id) => !leftOutHere.has(id)),
          )),
          ...(await this.stillLeftOut(
            orgId,
            w.state,
            erased,
            w.holders.filter((h) => leftOutHere.has(h.messageId)),
          )),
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
    for (const [sessionId, n] of removedByReput)
      gone.set(sessionId, (gone.get(sessionId) ?? 0) + n);
    return counted(outcomes, gone);
  }

  /**
   * Reads the session again after this sync wrote `written` to its holders, and writes the state it reads until the two
   * agree (or removes the holders of a conversation that no longer takes parts). Every writer ends this way, so a
   * state written from an older read never stands: its writer reads again after it. True when the holders were removed.
   */
  /**
   * Reads the rows this sync registered again, in one read, and puts again each whose words moved since (a regenerated
   * answer said at a new time, at the same revision): a put from an older read that landed after a newer sync's never
   * stands, as every writer reads again after its own put. Bounded; the next change's own sync carries on.
   */
  private async reputMoved(
    orgId: string,
    ready: ReadonlyArray<{
      target: PartSyncTarget;
      state: SessionState;
      holders: StoredHolder[];
      put: PartRegistration[];
    }>,
  ): Promise<Map<string, number>> {
    const removedBy = new Map<string, number>();
    let pending = ready
      .filter((w) => w.put.length > 0)
      .map((w) => ({ w, rows: w.put }));
    for (let attempt = 0; pending.length > 0; attempt += 1) {
      const now = new Map(
        (
          await this.conversations.currentPartVersions(
            orgId,
            pending.flatMap(({ rows }) => rows.map((r) => r.holder.messageId)),
          )
        )
          .filter((v) => !v.removed)
          .map((v) => [`${v.sessionId}:${v.messageId}`, v]),
      );
      const moved: PartRegistration[] = [];
      const next: typeof pending = [];
      for (const { w, rows } of pending) {
        const authors = new Map(
          w.holders.map((h) => [h.messageId, h.authorId]),
        );
        const again: PartRegistration[] = [];
        // Written by this sync and since retired, deleted or no longer a part: its holder goes again.
        const gone: string[] = [];
        for (const r of rows) {
          const v = now.get(`${r.holder.sessionId}:${r.holder.messageId}`);
          const fresh =
            v === undefined
              ? null
              : registrationFrom(
                  v,
                  w.state,
                  authors.get(r.holder.messageId) ?? r.holder.authorId,
                );
          if (fresh === null) gone.push(r.holder.messageId);
          else if (
            fresh.part.contentKey !== r.part.contentKey ||
            fresh.holder.contentHash !== r.holder.contentHash ||
            fresh.holder.contentRev !== r.holder.contentRev
          )
            again.push(fresh);
        }
        if (gone.length > 0) {
          const removed = await this.registry.removeHolders(
            orgId,
            w.target.sessionId,
            gone,
          );
          removedBy.set(
            w.target.sessionId,
            (removedBy.get(w.target.sessionId) ?? 0) + removed,
          );
          w.put = w.put.filter((r) => !gone.includes(r.holder.messageId));
        }
        if (again.length > 0) {
          moved.push(...again);
          next.push({ w, rows: again });
        }
      }
      if (moved.length === 0) return removedBy;
      if (attempt >= SETTLE_ATTEMPTS) throw new PartStateUnsettledError();
      await this.registry.putHolders(orgId, moved);
      pending = next;
    }
    return removedBy;
  }

  /** `settle` for each conversation this sync wrote state to; the ones whose holders it removed. */
  private async settleAll(
    orgId: string,
    wrote: ReadonlyMap<string, HolderState>,
  ): Promise<Map<string, number>> {
    const gone = new Map<string, number>();
    await Promise.all(
      [...wrote].map(async ([sessionId, written]) => {
        const removed = await this.settle(orgId, sessionId, written);
        if (removed !== null) gone.set(sessionId, removed);
      }),
    );
    return gone;
  }

  private async settle(
    orgId: string,
    sessionId: string,
    written: HolderState,
  ): Promise<number | null> {
    let last = written;
    for (let attempt = 0; ; attempt += 1) {
      const row = await this.conversations.findHarnessSession(sessionId, orgId);
      const state = row === null ? null : sessionState(row);
      if (state === null || !ingestsParts(state))
        return this.registry.removeHolders(orgId, sessionId);
      const want: HolderState = {
        suspended: state.memoryOff,
        projectId: state.projectId,
        agentKey: state.agentKey,
      };
      if (
        want.suspended === last.suspended &&
        want.projectId === last.projectId &&
        want.agentKey === last.agentKey
      )
        return null;
      // Never end on a write no read checked: the sync fails and is tried again.
      if (attempt >= SETTLE_ATTEMPTS) throw new PartStateUnsettledError();
      await this.registry.setSessionState(orgId, sessionId, want);
      last = want;
    }
  }

  /**
   * Of the rows this sync left out, those that still are: an edit since says whose words a row holds now, and the edit's
   * own sync registers it. A row that names nobody stays the author's it was registered with, as in the first look.
   */
  private async stillLeftOut(
    orgId: string,
    state: SessionState,
    erased: ReadonlySet<string>,
    holders: readonly StoredHolder[],
  ): Promise<string[]> {
    if (holders.length === 0) return [];
    const authors = new Map(holders.map((h) => [h.messageId, h.authorId]));
    const ids = [...authors.keys()];
    const now = new Set<string>();
    for (const v of await this.conversations.currentPartVersions(orgId, ids)) {
      if (v.removed) continue;
      const r = registrationFrom(v, state, authors.get(v.messageId));
      if (r !== null && !erased.has(r.part.authorId)) now.add(v.messageId);
    }
    return ids.filter((id) => !now.has(id));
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
